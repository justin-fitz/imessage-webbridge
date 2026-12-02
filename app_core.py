import asyncio
import hashlib
import os
import time
from typing import Protocol

from channel_map import ChannelMap
from config import Config
from imessage_reader import IMessageReader
from imessage_sender import IMessageSender
from models import ChatMessage


def _norm_text(text: str) -> str:
    """Text as compared between what was sent and what chat.db recorded."""
    import unicodedata
    return unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\ufffc", "").strip()


class MessageHandler(Protocol):
    async def forward_to_output(self, msg: ChatMessage) -> None: ...


class AppCore:
    def __init__(self, config: Config):
        self.config = config
        self.channel_map = ChannelMap(config.app.state_db)
        self.reader = IMessageReader(config.imessage.db_path, self.channel_map)
        self.sender = IMessageSender()
        self._handlers: list[MessageHandler] = []
        self._recently_sent: dict[str, float] = {}
        # For the health check: when chat.db was last read successfully, and
        # what went wrong if the latest read failed.
        self.last_poll_ok = time.time()
        self.last_poll_error = ""

    def add_handler(self, handler: MessageHandler):
        self._handlers.append(handler)

    async def poll_loop(self):
        while True:
            try:
                # In a worker thread: a slow or locked chat.db must not stall
                # the server (every page's connection shares this event loop).
                messages = await asyncio.to_thread(self.reader.poll)
                self.last_poll_ok, self.last_poll_error = time.time(), ""
                for msg in messages:
                    if self._should_skip(msg):
                        continue
                    for handler in self._handlers:
                        try:
                            await handler.forward_to_output(msg)
                        except Exception as e:
                            print(f"Handler error ({handler.__class__.__name__}): {e}")
            except Exception as e:
                self.last_poll_error = str(e)
                print(f"Poll error: {e}")
            await asyncio.sleep(self.config.imessage.poll_interval_seconds)

    def send_to_imessage(self, chat_identifier: str, chat_style: int, text: str | None = None,
                         file_path: str | None = None) -> tuple[bool, str]:
        """Hand a message to Messages.app. Returns (ok, error); `error` is the
        reason a send was rejected, so the UI can say so instead of showing a
        message as sent when it never left the Mac."""
        ok, err, _ = self.send_to_imessage_ex(chat_identifier, chat_style, text=text, file_path=file_path)
        return ok, err

    def send_to_imessage_ex(self, chat_identifier: str, chat_style: int, text: str | None = None,
                            file_path: str | None = None) -> tuple[bool, str, str | None]:
        """send_to_imessage, plus the chat_identifier the message really went
        to when it isn't `chat_identifier` (a group Messages only has under
        another id), else None."""
        service, chat_guids = self._chat_route(chat_identifier, chat_style)
        route = {"service": service, "chat_guids": chat_guids}
        if chat_style == 43:
            # Lets the sender find the group in Messages by who is in it when
            # Messages doesn't answer to chat.db's id for it.
            # And, failing that, load it by opening it (see _send_to_group).
            from contacts import get_group_members, get_group_open_ids, get_last_message_guid
            db_path = self.config.imessage.db_path
            route["members"] = get_group_members(db_path, chat_identifier)
            route["open_urls"] = [f"messages://open?groupid={g}" for g in get_group_open_ids(db_path, chat_identifier)]
            last = get_last_message_guid(db_path, chat_identifier)
            if last:
                route["open_urls"].append(f"messages://open?message-guid={last}")
        ok, errors, sent_to = True, [], None
        if file_path:
            if not self.sender.send_file(chat_identifier, chat_style, file_path, **route):
                ok = False
                errors.append(f"attachment: {self.sender.last_error or 'send failed'}")
            sent_to = sent_to or self._redirected(chat_identifier)
            self._mark_sent(sent_to or chat_identifier, None, os.path.basename(file_path))
        if text:
            if not self.sender.send_text(chat_identifier, chat_style, text, **route):
                ok = False
                errors.append(self.sender.last_error or "send failed")
            sent_to = sent_to or self._redirected(chat_identifier)
            self._mark_sent(sent_to or chat_identifier, text, None)
        return ok, "; ".join(str(e) for e in errors), sent_to

    def _redirected(self, chat_identifier: str) -> str | None:
        to = getattr(self.sender, "sent_to", None)
        return to if isinstance(to, str) and to and to != chat_identifier else None

    def _chat_route(self, chat_identifier: str, chat_style: int) -> tuple[str | None, list[str]]:
        """Resolve (service, chat guids) for a chat.

        The guids are chat.db's ids for this thread, most recently active
        first; Messages' `chat id` only accepts an exact one (a group may be
        "iMessage;+;chat…" or "SMS;+;chat…", not the "any;+;chat…" guess).
        The service (iMessage/SMS/RCS) matters for 1:1 chats, because an
        SMS-only recipient MUST be addressed on the SMS service or the send
        silently fails (see IMessageSender._send_to_buddy); groups are
        addressed by guid and get None.  Prefer the chat row; fall back to the
        handle's service.
        """
        try:
            import sqlite3
            conn = sqlite3.connect(f"file:{self.config.imessage.db_path}?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    """SELECT c.service_name, c.guid FROM chat c
                       WHERE c.chat_identifier = ?
                       ORDER BY (SELECT MAX(j.message_id) FROM chat_message_join j
                                 WHERE j.chat_id = c.ROWID) DESC, c.ROWID DESC""",
                    (chat_identifier,),
                ).fetchall()
                guids = [r[1] for r in rows if r[1]]
                if chat_style == 43:
                    return None, guids
                service = rows[0][0] if rows and rows[0][0] else None
                if not service:
                    hrow = conn.execute(
                        "SELECT service FROM handle WHERE id=? ORDER BY ROWID DESC LIMIT 1",
                        (chat_identifier,),
                    ).fetchone()
                    if hrow and hrow[0]:
                        service = hrow[0]
                return service, guids
            finally:
                conn.close()
        except Exception as e:
            print(f"Service lookup failed for {chat_identifier}: {e}", flush=True)
        return None, []

    def latest_message_rowid(self) -> int:
        """Highest message ROWID in chat.db, taken just before a send so the
        send's own row can be found afterwards."""
        import sqlite3
        try:
            conn = sqlite3.connect(f"file:{self.config.imessage.db_path}?mode=ro", uri=True)
            try:
                return conn.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0]
            finally:
                conn.close()
        except Exception as e:
            print(f"latest_message_rowid failed: {e}", flush=True)
            return 0

    def find_sent_row(self, chat_identifier: str, after_rowid: int, text: str | None = None,
                      attachment: bool = False, claimed=(), strict: bool = False,
                      rowid: int | None = None) -> tuple[int, int, bool] | None:
        """Our outgoing message in this chat newer than `after_rowid`, as
        (rowid, error, settled). None until Messages has written it to chat.db.
        A non-zero `error` is Messages' own "Not Delivered". Messages writes the
        row before it transmits (error=0, is_sent=0) and only sets the error
        once the send fails, which for SMS can be ~20s later; `settled` is True
        once the row is sent or delivered, so a pending row isn't taken as a
        success.

        Which row is ours: with `text` (or `attachment`), the oldest row not in
        `claimed` whose text is exactly that (or that carries an attachment),
        so a message typed on the phone at the same moment, or a second send
        from the page, is never mistaken for this one. If none matches and
        `strict` is False, the oldest unclaimed row. With neither, the newest
        row (the old rule). With `rowid`, that row and no other."""
        import sqlite3
        conn = sqlite3.connect(f"file:{self.config.imessage.db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                """SELECT m.ROWID, COALESCE(m.error, 0),
                          COALESCE(m.is_sent, 0) OR COALESCE(m.is_delivered, 0)
                          OR COALESCE(m.date_delivered, 0) != 0,
                          m.text, m.attributedBody, m.cache_has_attachments
                   FROM message m
                   JOIN chat_message_join cmj ON m.ROWID = cmj.message_id
                   JOIN chat c ON cmj.chat_id = c.ROWID
                   WHERE c.chat_identifier = ? AND m.is_from_me = 1 AND m.ROWID > ?
                     AND m.item_type = 0 AND m.associated_message_type = 0
                     AND (? IS NULL OR m.ROWID = ?)
                   ORDER BY m.ROWID ASC LIMIT 50""",
                (chat_identifier, after_rowid, rowid, rowid),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return None
        result = lambda r: (r[0], r[1], bool(r[2]))
        if rowid is not None or (text is None and not attachment):
            return result(rows[-1])
        free = [r for r in rows if r[0] not in claimed]
        want = _norm_text(text) if text is not None else None
        for r in free:
            if want is not None:
                body = r[3]
                if body is None and r[4]:
                    body = self.reader._extract_attributed_text(r[4])
                if body is not None and _norm_text(body) == want:
                    return result(r)
            elif r[5]:
                return result(r)
        if strict or not free:
            return None
        return result(free[0])

    def _should_skip(self, msg: ChatMessage) -> bool:
        if msg.is_from_me and self._was_recently_sent(msg):
            return True
        return False

    def _mark_sent(self, chat_identifier: str, text: str | None, filename: str | None):
        key = self._dedup_key(chat_identifier, text, filename)
        self._recently_sent[key] = time.time()

    def _was_recently_sent(self, msg: ChatMessage) -> bool:
        if msg.text:
            key = self._dedup_key(msg.chat_identifier, msg.text, None)
            sent_at = self._recently_sent.get(key)
            if sent_at and (time.time() - sent_at) < 30:
                del self._recently_sent[key]
                return True

        for att in msg.attachments:
            key = self._dedup_key(msg.chat_identifier, None, att.transfer_name)
            sent_at = self._recently_sent.get(key)
            if sent_at and (time.time() - sent_at) < 30:
                del self._recently_sent[key]
                return True

        now = time.time()
        self._recently_sent = {k: v for k, v in self._recently_sent.items() if now - v < 60}

        return False

    @staticmethod
    def _dedup_key(chat_identifier: str, text: str | None, filename: str | None) -> str:
        content = text or filename or ""
        return hashlib.md5(f"{chat_identifier}:{content}".encode()).hexdigest()
