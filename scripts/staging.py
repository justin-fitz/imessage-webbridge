"""A staging copy of the bridge: same code, a made-up chat.db, a pretend Messages.

    venv-brew/bin/python scripts/staging.py            # http://127.0.0.1:8099, demo data
    venv-brew/bin/python scripts/staging.py --real-db  # your real chat.db, read-only

Nothing here can send a message, sign in to the live bridge, or push a login
alert: the sender is replaced by one that only writes rows into the demo
database (the way Messages would), and login notifications are off. Its
files live in staging/ (git-ignored); the sign-in password is generated on
first run and kept in staging/password.
"""
import argparse
import os
import re
import secrets
import sqlite3
import sys
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STAGING = os.path.join(REPO, "staging")
REAL_DB = os.path.expanduser("~/Library/Messages/chat.db")
APPLE_EPOCH = 978307200


def _now_ns() -> int:
    return int((time.time() - APPLE_EPOCH) * 1e9)


class DemoDb:
    """Writes to the demo chat.db the way Messages does, for tests to drive."""

    def __init__(self, path: str):
        self.path = path

    def _conn(self):
        return sqlite3.connect(self.path, timeout=5)

    @classmethod
    def create(cls, path: str, schema_from: str = REAL_DB) -> "DemoDb":
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.unlink(path + suffix)
        src = sqlite3.connect(f"file:{schema_from}?mode=ro", uri=True)
        stmts = [r[0] for r in src.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND type IN ('table', 'index') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY type DESC")]   # tables, then indexes; no triggers
        src.close()
        conn = sqlite3.connect(path)
        for s in stmts:
            conn.execute(s)
        conn.commit()
        conn.close()
        db = cls(path)
        db._seed()
        return db

    def _seed(self):
        people = ["+15550000001", "+15550000002", "+15550000003", "+15550000004"]
        c = self._conn()
        for i, num in enumerate(people, start=1):
            c.execute("INSERT INTO handle (ROWID, id, service) VALUES (?, ?, 'iMessage')", (i, num))
            c.execute("INSERT INTO chat (ROWID, guid, chat_identifier, service_name, style, display_name, group_id) "
                      "VALUES (?, ?, ?, 'iMessage', 45, '', ?)", (i, f"any;-;{num}", num, f"GID-{i:04d}-AAAA"))
            c.execute("INSERT INTO chat_handle_join (chat_id, handle_id) VALUES (?, ?)", (i, i))
        c.execute("INSERT INTO chat (ROWID, guid, chat_identifier, service_name, style, display_name, group_id) "
                  "VALUES (10, 'any;+;chat1000000000000001', 'chat1000000000000001', 'iMessage', 43, '', 'GID-0010-AAAA')")
        for h in (1, 2):
            c.execute("INSERT INTO chat_handle_join (chat_id, handle_id) VALUES (10, ?)", (h,))
        c.commit()
        c.close()
        base = _now_ns() - 200 * 60 * 10**9
        rowid = 1000
        for n in range(130):
            for chat in (1, 2, 3, 10):
                rowid += 10        # gaps: tests insert "missed" rows between existing ones
                self.add_message(chat_rowid=chat, text=f"chat{chat} message {n}", from_me=(n % 3 == 0),
                                 rowid=rowid, when=base + n * 60 * 10**9 + chat, handle=1 if chat == 10 else chat)

    def chat_rowid(self, chat_identifier: str) -> int:
        c = self._conn()
        try:
            return c.execute("SELECT ROWID FROM chat WHERE chat_identifier = ? ORDER BY ROWID LIMIT 1",
                             (chat_identifier,)).fetchone()[0]
        finally:
            c.close()

    def max_rowid(self) -> int:
        c = self._conn()
        try:
            return c.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0]
        finally:
            c.close()

    def add_message(self, chat_identifier: str | None = None, text: str | None = "", from_me: bool = False,
                    rowid: int | None = None, when: int | None = None, chat_rowid: int | None = None,
                    handle: int | None = None, reaction_to: int | None = None, reaction_type: int = 2000,
                    sent: bool = True, error: int = 0, link: bool = True) -> int:
        """Insert one message (and its chat link unless link=False). Returns its ROWID."""
        if chat_rowid is None:
            chat_rowid = self.chat_rowid(chat_identifier)
        c = self._conn()
        try:
            if handle is None:
                row = c.execute("SELECT handle_id FROM chat_handle_join WHERE chat_id = ? LIMIT 1", (chat_rowid,)).fetchone()
                handle = row[0] if row else 0
            if rowid is None:
                rowid = c.execute("SELECT COALESCE(MAX(ROWID), 0) + 10 FROM message").fetchone()[0]
            assoc_guid, assoc_type = None, 0
            if reaction_to is not None:
                target = c.execute("SELECT guid FROM message WHERE ROWID = ?", (reaction_to,)).fetchone()[0]
                assoc_guid, assoc_type = f"p:0/{target}", reaction_type
            when = when or _now_ns()
            c.execute(
                "INSERT INTO message (ROWID, guid, text, handle_id, service, date, is_from_me, is_sent, is_delivered, "
                "is_read, error, item_type, associated_message_type, associated_message_guid, date_delivered) "
                "VALUES (?, ?, ?, ?, 'iMessage', ?, ?, ?, ?, ?, ?, 0, ?, ?, 0)",
                (rowid, f"DEMO-{rowid:08d}-{secrets.token_hex(4)}", text, 0 if from_me else handle, when,
                 int(from_me), int(from_me and sent), 0, int(from_me), error, assoc_type, assoc_guid))
            if link:
                c.execute("INSERT INTO chat_message_join (chat_id, message_id, message_date) VALUES (?, ?, ?)",
                          (chat_rowid, rowid, when))
            c.commit()
            return rowid
        finally:
            c.close()

    def add_attachment(self, message_rowid: int, path: str, mime: str = "image/png") -> None:
        c = self._conn()
        try:
            guid = f"ATT-{secrets.token_hex(6)}"
            aid = c.execute("INSERT INTO attachment (guid, original_guid, filename, mime_type, transfer_name, total_bytes, "
                            "transfer_state) VALUES (?, ?, ?, ?, ?, ?, 5)",
                            (guid, guid, path, mime, os.path.basename(path), os.path.getsize(path))).lastrowid
            c.execute("INSERT INTO message_attachment_join (message_id, attachment_id) VALUES (?, ?)", (message_rowid, aid))
            c.execute("UPDATE message SET cache_has_attachments = 1 WHERE ROWID = ?", (message_rowid,))
            c.commit()
        finally:
            c.close()

    def link(self, rowid: int, chat_identifier: str) -> None:
        self.run("INSERT INTO chat_message_join (chat_id, message_id, message_date) VALUES (?, ?, 0)",
                 (self.chat_rowid(chat_identifier), rowid))

    def run(self, sql: str, args: tuple = ()) -> None:
        c = self._conn()
        try:
            c.execute(sql, args)
            c.commit()
        finally:
            c.close()

    def delete_message(self, rowid: int) -> None:
        self.run("DELETE FROM chat_message_join WHERE message_id = ?", (rowid,))
        self.run("DELETE FROM message WHERE ROWID = ?", (rowid,))

    def count(self, where: str, args: tuple = ()) -> int:
        c = self._conn()
        try:
            return c.execute(f"SELECT COUNT(*) FROM message WHERE {where}", args).fetchone()[0]
        finally:
            c.close()


class FakeSender:
    """Stands in for IMessageSender: 'sending' writes the row Messages would.

    Words in the text choose how Messages behaves, for tests:
      [fail]  refuses outright (an AppleScript error; nothing is written)
      [slow]  the AppleScript times out, but the message goes out 3s later
      [lost]  the AppleScript times out and nothing is ever written
      [error] the row is written, then Messages marks it Not Delivered
      [rival] another message of mine reaches the chat first; this one 2.5s later
    """

    def __init__(self, db: DemoDb | None):
        self.db = db
        self.last_error = ""
        self.sent_to = None
        self.calls: list[tuple] = []

    def _later(self, delay: float, fn) -> None:
        threading.Timer(delay, fn).start()

    def send_text(self, chat_identifier, chat_style, text, **_route) -> bool:
        self.last_error, self.sent_to = "", None
        self.calls.append((chat_identifier, text))
        if self.db is None:
            self.last_error = "staging on the real database: sending is switched off"
            return False
        if "[fail]" in text:
            self.last_error = "Messages got an error: demo refusal (-1708)"
            return False
        write = lambda: self.db.add_message(chat_identifier, text, from_me=True)
        if "[rival]" in text:
            # Something else of mine lands in the chat first (typed on the phone).
            self.db.add_message(chat_identifier, "typed on my phone just then", from_me=True)
            self._later(2.5, write)
            return True
        if "[slow]" in text:
            self._later(3.0, write)
            self.last_error = "Messages did not respond within 10s"
            return False
        if "[lost]" in text:
            self.last_error = "Messages did not respond within 10s"
            return False
        rowid = write()
        if "[error]" in text:
            self._later(1.5, lambda: self.db.run("UPDATE message SET error = 22, is_sent = 0 WHERE ROWID = ?", (rowid,)))
        return True

    def send_file(self, chat_identifier, chat_style, file_path, **_route) -> bool:
        self.last_error, self.sent_to = "staging: attachments aren't sent", None
        return False

    def create_group_and_send(self, recipients, text, db_path, exclude=None):
        return False, None, "staging: new groups aren't created"

    def find_loaded_groups(self, members):
        return []

    messages_down = ""       # set to a reason to make Messages look unresponsive

    def check_messages(self):
        return (not self.messages_down), self.messages_down


def build_app(port: int = 8099, real_db: bool = False, fresh: bool = True):
    """(app, core, demo_db, password). demo_db is None with real_db."""
    sys.path.insert(0, REPO)
    os.chdir(REPO)
    os.makedirs(STAGING, mode=0o700, exist_ok=True)
    pw_file = os.path.join(STAGING, "password")
    if not os.path.exists(pw_file):
        with open(pw_file, "w") as f:
            f.write(f"stg-{secrets.token_hex(8)}7q")
        os.chmod(pw_file, 0o600)
    password = open(pw_file).read().strip()
    demo = None
    db_path = REAL_DB
    if not real_db:
        db_path = os.path.join(STAGING, "chat.db")
        demo = DemoDb.create(db_path) if fresh or not os.path.exists(db_path) else DemoDb(db_path)
    state_db = os.path.join(STAGING, "bridge.db")
    if fresh:
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(state_db + suffix):
                os.unlink(state_db + suffix)
    cfg_path = os.path.join(STAGING, "config.yaml")
    with open(cfg_path, "w") as f:
        f.write(f"""imessage:
  db_path: "{db_path}"
  attachments_path: "{os.path.join(STAGING, 'attachments')}/"
  poll_interval_seconds: 1
app:
  state_db: "{state_db}"
  temp_dir: "{os.path.join(STAGING, 'tmp')}/"
web:
  host: "127.0.0.1"
  port: {port}
  password: "{password}"
  login_notify: false
""")
    os.chmod(cfg_path, 0o600)
    from app_core import AppCore
    from config import load_config
    from web_server import create_app
    core = AppCore(load_config(cfg_path))
    core.sender = FakeSender(demo)
    app = create_app(core)
    app.state.health.interval = 1.0          # tests shouldn't wait a minute for a banner
    app.state.unanswered_send_wait = 10.0
    return app, core, demo, password


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--real-db", action="store_true", help="read your real chat.db (read-only; sending stays off)")
    ap.add_argument("--keep", action="store_true", help="keep the demo database from the last run")
    args = ap.parse_args()
    import uvicorn
    app, _core, _demo, _pw = build_app(args.port, args.real_db, fresh=not args.keep)
    print(f"Staging bridge on http://127.0.0.1:{args.port}  (password in staging/password)", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
