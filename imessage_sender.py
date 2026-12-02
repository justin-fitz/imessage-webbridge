import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time


# How long to wait before deleting a staged attachment.  The AppleScript
# `send` call returns immediately, but Messages.app reads the file off disk
# asynchronously a moment later.  Deleting too soon produces a "Delivered"
# message with no attachment (a silent image-send failure).  60s is generous
# headroom even for large images on a slow uplink.
_STAGED_CLEANUP_DELAY = 60.0


def _deferred_unlink(path: str, delay: float = _STAGED_CLEANUP_DELAY) -> None:
    """Delete a file after a delay, on a daemon thread.

    Gives Messages.app time to read & transmit a staged attachment before the
    file is removed.  Runs as a daemon so it never blocks process shutdown.
    """
    def _worker():
        time.sleep(delay)
        try:
            os.unlink(path)
        except OSError:
            pass
    threading.Thread(target=_worker, daemon=True).start()


# Only allow phone numbers, emails, and iMessage group chat IDs
_BUDDY_PATTERN = re.compile(r"^[+\d\w@.\-]+$")
_GROUP_PATTERN = re.compile(r"^(chat)?[a-f0-9]+$")
# A chat.db chat guid, e.g. "SMS;-;+15551234567" or "any;-;user@example.com"
_CHAT_GUID_PATTERN = re.compile(r"^[A-Za-z]+;[-+];[+\w@.\-]+$")


def _validate_identifier(identifier: str, chat_style: int) -> bool:
    if chat_style == 43:
        return bool(_GROUP_PATTERN.fullmatch(identifier))
    return bool(_BUDDY_PATTERN.fullmatch(identifier))


def _staging_dir() -> str:
    """Return the directory used to stage attachments for Messages.app.

    On macOS 26 (Tahoe), Messages' transcoder agent (IMTranscoderAgent) is
    sandboxed by TCC and can ONLY read attachment files from media-blessed
    locations such as ~/Pictures.  Files under /tmp, ~/Documents, or project-
    local paths are accepted by the AppleScript `send` (which returns success!)
    but then fail to ingest: the attachment row lands in transfer_state=6 with
    its filename still pointing at the original path, the image is never copied
    into ~/Library/Messages/Attachments, and the recipient gets a "Delivered"
    message with NO image.

    Empirically verified on this host (2026-06-15):
      ~/Pictures/...        -> transfer_state=5 (ingested, transmits)  OK
      ~/Library/Messages/.. -> transfer_state=5                        OK
      ~/Documents/...       -> transfer_state=6 (stuck, no transmit)   FAIL
      /tmp/...              -> transfer_state=6                        FAIL

    A hidden subfolder of ~/Pictures inherits the blessed status and keeps the
    Pictures root uncluttered.
    """
    d = os.path.expanduser("~/Pictures/.imsg-webbridge-staging")
    os.makedirs(d, exist_ok=True)
    return d


def _stage_for_applescript(file_path: str) -> str:
    """Copy a file into a Messages-readable directory so the attachment ingests.

    See _staging_dir() for the macOS 26 TCC rationale — the staging location
    MUST be under ~/Pictures or Messages silently drops the attachment.

    Returns the path to the staged copy (caller must delete it when done).
    Falls back to the original path if the copy fails.
    """
    tmp_path = None
    try:
        ext = os.path.splitext(file_path)[1] or ".bin"
        fd, tmp_path = tempfile.mkstemp(suffix=ext, dir=_staging_dir())
        os.close(fd)
        shutil.copy2(file_path, tmp_path)
        os.chmod(tmp_path, 0o644)
        return tmp_path
    except OSError as e:
        print(f"Warning: could not stage file for AppleScript: {e}")
        if tmp_path:
            # Don't leave the empty placeholder behind in ~/Pictures.
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return file_path


def _as_str(s: str) -> str:
    """Escape a Python string for safe inclusion as an AppleScript string literal.

    AppleScript string literals only need backslash and double-quote escaped.
    We use this instead of passing values via `system attribute` (env vars) or
    `on run argv` because — verified empirically on macOS 26 — `POSIX file`
    only attaches correctly when given a COMPILE-TIME LITERAL path.  Passing the
    path through any runtime indirection (env var, argv item) makes AppleScript
    report success (rc=0) but silently drop the attachment: the message ships
    empty with no attachment row in chat.db.  See the
    apple/imessage-attachment-debugging skill for the full investigation.
    """
    return s.replace("\\", "\\\\").replace('"', '\\"')


_VALID_SERVICES = {"iMessage", "SMS", "RCS"}


def _service_keyword(service: str | None) -> str:
    """Map a chat.db service name to an AppleScript `service type` keyword.

    Defaults to iMessage for unknown/None so behaviour is unchanged for the
    common case.  Only iMessage/SMS/RCS are real service types in Messages.
    """
    return service if service in _VALID_SERVICES else "iMessage"


def _latest_rowid(db_path: str) -> int:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            return conn.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def _group_sent_since(db_path: str, recipients: list[str], since_rowid: int) -> str | None:
    """chat_identifier of a group whose members are exactly `recipients` and
    that has a message from us newer than `since_rowid`."""
    from contacts import _normalize_identifier
    target = {_normalize_identifier(r) for r in recipients if r}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute("""
                SELECT c.ROWID, c.chat_identifier, h.id FROM chat c
                JOIN chat_handle_join chj ON chj.chat_id = c.ROWID
                JOIN handle h ON h.ROWID = chj.handle_id
                WHERE c.style = 43 AND c.ROWID IN (
                    SELECT cmj.chat_id FROM chat_message_join cmj
                    JOIN message m ON m.ROWID = cmj.message_id
                    WHERE m.ROWID > ? AND m.is_from_me = 1)
            """, (since_rowid,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    chats: dict[int, tuple[str, set]] = {}
    for rowid, ident, handle in rows:
        chats.setdefault(rowid, (ident, set()))[1].add(_normalize_identifier(handle))
    for ident, members in chats.values():
        if members == target:
            return ident
    return None


_MESSAGES_SDEF = "/System/Applications/Messages.app/Contents/Resources/Messages.sdef"


def _messages_can_make_chats() -> bool:
    """Whether this macOS's Messages still scripts `make new text chat`."""
    try:
        with open(_MESSAGES_SDEF, encoding="utf-8") as f:
            return 'name="text chat"' in f.read()
    except OSError:
        return True  # can't tell; let the attempt say why


def _screen_locked() -> bool:
    try:
        out = subprocess.run(["ioreg", "-n", "Root", "-d1", "-a"], capture_output=True, timeout=3).stdout
        import plistlib
        users = plistlib.loads(out).get("IOConsoleUsers", [])
        return any(u.get("CGSSessionScreenIsLocked") for u in users)
    except Exception:
        return False


# The only URLs handed to Messages: open a group by its chat.db group_id, or
# the chat holding a message by that message's guid (ids are UUIDs/digests).
_OPEN_URL_PATTERN = re.compile(r"^messages://open\?(groupid|message-guid)=[0-9A-Za-z\-]{8,80}$")
# How long Messages gets to load a group after being told to open it
# (measured: about 1s).
_GROUP_LOAD_WAIT = 6.0


def _open_url(url: str) -> bool:
    """Hand a URL to its app in the background (no focus change)."""
    try:
        return subprocess.run(["open", "-g", url], capture_output=True, timeout=10).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


class IMessageSender:
    def __init__(self):
        # Why the most recent send failed (AppleScript stderr), for the UI.
        self.last_error = ""
        # chat_identifier the most recent group send actually went to, when
        # Messages only had these people under a different group.
        self.sent_to: str | None = None

    def send_text(self, chat_identifier: str, chat_style: int, text: str, service: str | None = None,
                  chat_guids: list[str] | None = None, members: list[str] | None = None,
                  open_urls: list[str] | None = None) -> bool:
        self.last_error = ""
        self.sent_to = None
        if not _validate_identifier(chat_identifier, chat_style):
            print(f"Invalid chat identifier: {chat_identifier}")
            self.last_error = "invalid chat identifier"
            return False
        if chat_style == 43:
            return self._send_to_group(chat_identifier, text=text, chat_guids=chat_guids, members=members,
                                       open_urls=open_urls)
        if self._send_to_buddy(chat_identifier, text=text, service=service):
            return True
        # Fall back to the existing thread itself, addressed by its chat.db
        # guid, so Messages routes it on whatever service that thread uses.
        # Covers a service keyword this macOS build's AppleScript rejects.
        chat_guid = next((g for g in chat_guids or [] if _CHAT_GUID_PATTERN.fullmatch(g)), None)
        if chat_guid:
            first_error = self.last_error
            print(f"[IMSG-SEND] participant send failed ({first_error}); retrying via chat id {chat_guid!r}", flush=True)
            script = """
tell application "Messages"
    send (system attribute "IMSG_TEXT") to chat id "%CHAT_ID%"
end tell
""".replace("%CHAT_ID%", _as_str(chat_guid))
            if self._run_applescript(script, env_text=text):
                return True
            self.last_error = f"{first_error} / via chat id: {self.last_error}"
        return False

    def send_file(self, chat_identifier: str, chat_style: int, file_path: str, service: str | None = None,
                  chat_guids: list[str] | None = None, members: list[str] | None = None,
                  open_urls: list[str] | None = None) -> bool:
        self.last_error = ""
        self.sent_to = None
        if not _validate_identifier(chat_identifier, chat_style):
            print(f"Invalid chat identifier: {chat_identifier}")
            self.last_error = "invalid chat identifier"
            return False
        # Messages.app's sandbox can only access standard user directories (/tmp,
        # ~/Downloads, ~/Desktop, ~/Documents).  Arbitrary project-relative paths
        # (e.g. tmp/ inside the webbridge directory) are silently inaccessible,
        # causing the AppleScript to create an empty message with no attachment.
        # Copy the file to a temporary path under /tmp that Messages.app can read.
        tmp_path = _stage_for_applescript(file_path)
        print(f"[IMSG-DIAG] send_file id={chat_identifier!r} style={chat_style} "
              f"orig={file_path!r} staged={tmp_path!r} "
              f"staged_exists={os.path.isfile(tmp_path)}", flush=True)
        try:
            if chat_style == 43:
                return self._send_to_group(chat_identifier, file_path=tmp_path, chat_guids=chat_guids,
                                           members=members, open_urls=open_urls)
            return self._send_to_buddy(chat_identifier, file_path=tmp_path, service=service)
        finally:
            # Defer cleanup of the staged copy.  The AppleScript `send` returns
            # immediately but Messages.app reads the file asynchronously; deleting
            # it synchronously here races the read and produces a "Delivered"
            # message with no attachment.  Delete on a delay instead.
            if tmp_path and tmp_path != file_path:
                _deferred_unlink(tmp_path)

    def check_messages(self) -> tuple[bool, str]:
        """Whether Messages answers AppleScript right now: (ok, why not).
        Read-only and cheap; also starts Messages if it isn't running."""
        rc, _out, err = self._osascript_out('tell application "Messages" to count services', timeout=8)
        return rc == 0, "" if rc == 0 else err[:200]

    def _send_to_buddy(self, identifier: str, text: str | None = None, file_path: str | None = None,
                       service: str | None = None) -> bool:
        # Send to `participant "id" of <service>` rather than the legacy
        # `buddy "id"` form.  On macOS 26 (Tahoe), `buddy "<number>"` only
        # resolves iMessage contacts — for an SMS-only number it raises
        # "AppleEvent handler failed", or (via the `send ... to buddy`
        # shortcut) writes a chat.db row marked is_sent=1 that is NEVER
        # actually transmitted.  Addressing the participant on an explicit
        # service routes correctly for both iMessage and SMS.  Verified
        # 2026-07-14: SMS to +13135450117 wrote is_sent=1 rows but never
        # delivered until switched to `participant ... of (SMS service)`.
        svc = _service_keyword(service)
        if text is not None:
            # Text is passed via env var to prevent AppleScript injection.  This
            # works reliably for text (unlike file paths — see _as_str).
            script = """
tell application "Messages"
    set targetService to 1st service whose service type = %SERVICE%
    send (system attribute "IMSG_TEXT") to participant "%IDENTIFIER%" of targetService
end tell
""".replace("%SERVICE%", svc).replace("%IDENTIFIER%", _as_str(identifier))
            return self._run_applescript(script, env_text=text)
        else:
            # File path MUST be a compile-time literal or Messages silently drops
            # the attachment (verified on macOS 26).  Escape it as an AppleScript
            # string literal instead of passing via env var / argv.
            script = """
tell application "Messages"
    set targetService to 1st service whose service type = %SERVICE%
    send (POSIX file "%FILE%") to participant "%IDENTIFIER%" of targetService
end tell
""".replace("%SERVICE%", svc).replace("%FILE%", _as_str(file_path)).replace("%IDENTIFIER%", _as_str(identifier))
            return self._run_applescript(script, env_file=file_path)

    def _send_to_group(self, chat_identifier: str, text: str | None = None, file_path: str | None = None,
                       chat_guids: list[str] | None = None, members: list[str] | None = None,
                       open_urls: list[str] | None = None) -> bool:
        # Messages resolves `chat id` only by the thread's exact guid, whose
        # prefix is the service it was created on ("iMessage;+;chat…",
        # "SMS;+;chat…", "RCS;+;chat…") or "any;+;chat…" on newer builds.
        # Guessing "any;" fails with -1728 ("Can't get chat id") for a group
        # stored under a service prefix, so try chat.db's own guids first and
        # then each prefix.  Only move on when the chat wasn't found: any other
        # error may mean Messages took the message, and a retry would double it.
        candidates = [g for g in chat_guids or [] if _CHAT_GUID_PATTERN.fullmatch(g)]
        for prefix in ("any", "iMessage", "SMS", "RCS"):
            candidates.append(f"{prefix};+;{chat_identifier}")
        candidates = list(dict.fromkeys(candidates))
        errors = []
        for chat_id in candidates:
            if self._send_to_chat_id(chat_id, text, file_path):
                if errors:
                    print(f"[IMSG-SEND] group {chat_identifier!r} sent via {chat_id!r}", flush=True)
                return True
            errors.append(self.last_error)
            if "-1728" not in self.last_error:
                self.last_error = errors[-1] if len(errors) == 1 else (
                    f"Messages has no chat for this group (tried {len(errors)} ids): {errors[-1]}")
                return False

        # Every id was "not found", so nothing has been sent yet.  Messages on
        # macOS 26+ only exposes its ~220 most recently active conversations
        # to AppleScript, and it keeps groups with the same people as one
        # conversation under whichever id it likes.  So: look for a loaded
        # chat with exactly these people; failing that, have Messages open
        # the group (which loads it) and look again.  Then send there, once.
        target = self._locate_group(candidates, members)
        for url in ([] if target else open_urls or []):
            if not _OPEN_URL_PATTERN.fullmatch(url):
                continue
            print(f"[IMSG-SEND] group {chat_identifier!r} isn't loaded in Messages; opening it ({url})", flush=True)
            if not _open_url(url):
                continue
            deadline = time.time() + _GROUP_LOAD_WAIT
            while not target and time.time() < deadline:
                time.sleep(0.5)
                target = self._locate_group(candidates, members)
            if target:
                break
        if target:
            if target not in candidates:
                print(f"[IMSG-SEND] group {chat_identifier!r}: Messages has these people as {target!r}", flush=True)
            if self._send_to_chat_id(target, text, file_path):
                if target.split(";+;", 1)[1] != chat_identifier:
                    self.sent_to = target.split(";+;", 1)[1]
                return True
            # Whatever the error, this was the one attempt: no further tries.
            # (-1728 is dropped from the reason so no caller starts a new
            # group on top of a chat Messages demonstrably has.)
            self.last_error = f"sending to {target}: {self.last_error}".replace("(-1728)", "(not found)")
            return False

        self.last_error = (
            f"Messages on this Mac has no conversation with exactly these people, and couldn't open this "
            f"group either. [tried {len(errors)} ids: {errors[-1]}]")
        return False

    def _locate_group(self, candidates: list[str], members: list[str] | None) -> str | None:
        """The loaded Messages chat to send to: one of `candidates` (the
        group's own ids) if loaded, else the first with exactly `members`."""
        from contacts import _normalize_identifier
        loaded = self._list_loaded_groups()
        ids = {chat_id for chat_id, _ in loaded}
        for c in candidates:
            if c in ids:
                return c
        target = {_normalize_identifier(m) for m in members or [] if m}
        if len(target) < 2:
            return None
        return next((chat_id for chat_id, handles in loaded if handles == target), None)

    def _send_to_chat_id(self, chat_id: str, text: str | None, file_path: str | None) -> bool:
        if text is not None:
            script = """
tell application "Messages"
    set targetChat to chat id "%CHAT_ID%"
    send (system attribute "IMSG_TEXT") to targetChat
end tell
""".replace("%CHAT_ID%", _as_str(chat_id))
            return self._run_applescript(script, env_text=text)
        # File path must be a literal (see _send_to_buddy).
        script = """
tell application "Messages"
    set targetChat to chat id "%CHAT_ID%"
    send (POSIX file "%FILE%") to targetChat
end tell
""".replace("%CHAT_ID%", _as_str(chat_id)).replace("%FILE%", _as_str(file_path))
        return self._run_applescript(script, env_file=file_path)

    # Two Apple events for the whole list (ids, then members); measured at
    # ~0.1s for 224 chats.  A per-chat loop takes seconds and blocks Messages,
    # which makes the bridge's own sends time out meanwhile.
    _LIST_GROUPS_SCRIPT = """
tell application "Messages"
    set chatIds to id of every chat
    set chatHandles to handle of participants of every chat
end tell
set AppleScript's text item delimiters to ","
set out to ""
repeat with i from 1 to count of chatIds
    set out to out & (item i of chatIds) & tab & ((item i of chatHandles) as text) & linefeed
end repeat
return out
"""

    def _list_loaded_groups(self) -> list[tuple[str, set]]:
        """(chat id, normalized member handles) for each group chat Messages
        has loaded, in Messages' order. [] when Messages can't be asked."""
        from contacts import _normalize_identifier
        rc, out, err = self._osascript_out(self._LIST_GROUPS_SCRIPT, timeout=8)
        if rc != 0:
            print(f"[IMSG-SEND] couldn't list Messages' chats: {err[:160]}", flush=True)
            return []
        found = []
        for line in out.splitlines():
            chat_id, _, handles = line.partition("\t")
            chat_id = chat_id.strip()
            if ";+;" in chat_id and _CHAT_GUID_PATTERN.fullmatch(chat_id):
                found.append((chat_id, {_normalize_identifier(h) for h in handles.split(",") if h.strip()}))
        return found

    def find_loaded_groups(self, members: list[str]) -> list[str]:
        """Ids of the group chats Messages has loaded whose members are exactly
        `members`, as Messages lists them. [] when none."""
        from contacts import _normalize_identifier
        target = {_normalize_identifier(m) for m in members if m}
        return [chat_id for chat_id, handles in self._list_loaded_groups() if handles == target]

    def create_group_and_send(self, recipients: list[str], text: str, db_path: str,
                              exclude: str | None = None) -> tuple[bool, str | None, str]:
        """Start a NEW group thread with `recipients` by sending `text` to it.

        Messages has no reliable scripting call for this, so try in order:
          1. AppleScript `make new text chat`, only where Messages' dictionary
             still has it (macOS 26+ removed it: "Can't get text chat").
          2. Open Messages' compose URL (sms:a,b?body=...) which pre-fills a new
             group draft, then press Return via System Events. This needs the
             bridge's python to be allowed to control System Events and to have
             Accessibility, and the screen to be unlocked; each is checked first,
             so a missing one fails at once with the reason, not after a hang.
        Success is only claimed once chat.db shows a new message from us in a
        group whose members exactly match `recipients` (Messages may reuse an
        older group with the same people, `exclude` included). Returns
        (ok, chat_identifier, error).
        """
        for r in recipients:
            if not _BUDDY_PATTERN.fullmatch(r):
                return False, None, f"invalid recipient {r!r}"
        since = _latest_rowid(db_path)
        attempts: list[str] = []
        print(f"[IMSG-GROUP] starting a group with {len(recipients)} people"
              + (f" (replacing {exclude!r})" if exclude else ""), flush=True)

        # 1. scripting API
        if _messages_can_make_chats():
            parts = ", ".join(f'participant "{_as_str(r)}" of targetService' for r in recipients)
            script = """
tell application "Messages"
    set targetService to 1st service whose service type = iMessage
    set theChat to make new text chat with properties {participants:{%PARTS%}}
    send (system attribute "IMSG_TEXT") to theChat
end tell
""".replace("%PARTS%", parts)
            env = os.environ.copy(); env["IMSG_TEXT"] = text
            rc, err = self._osascript(script, timeout=15, env=env)
            if rc == 0 or "-1728" not in err:
                # It may have sent (a timeout included): look before anything else.
                found = self._wait_for_group(db_path, recipients, since)
                if found:
                    print(f"[IMSG-GROUP] make new text chat sent in {found!r}", flush=True)
                    return True, found, ""
                attempts.append("make new text chat: " + (err[:160] or "rc=0 but no message appeared"))
                if rc != 0:
                    # Not a clean "can't": it may still land; never send twice.
                    return False, None, attempts[-1]
            else:
                attempts.append(f"make new text chat: {err[:160]}")
        else:
            attempts.append("Messages on this macOS has no scripting command to start a group")
        print(f"[IMSG-GROUP] {attempts[-1]}; trying the compose window", flush=True)

        # 2. compose URL + Return, after checking it can work at all
        blocker = self._ui_send_blocker()
        if blocker:
            attempts.append(blocker)
            print("[IMSG-GROUP] " + " | ".join(attempts), flush=True)
            return False, None, " | ".join(attempts)
        from urllib.parse import quote
        url = "sms:" + ",".join(recipients) + "?body=" + quote(text, safe="")
        script2 = """
tell application "Messages" to activate
delay 0.5
open location "%URL%"
delay 2.5
tell application "System Events" to tell process "Messages" to keystroke return
""".replace("%URL%", _as_str(url))
        rc, err = self._osascript(script2, timeout=20)
        # Even a failed or hung script may have pressed Return: check chat.db.
        found = self._wait_for_group(db_path, recipients, since, timeout=8.0)
        if found:
            print(f"[IMSG-GROUP] compose window sent in {found!r}", flush=True)
            return True, found, ""
        attempts.append(f"compose URL: {err[:160]}" if rc != 0 else
                        "compose URL: pressed Return but no message to these people appeared in chat.db")
        print("[IMSG-GROUP] " + " | ".join(attempts), flush=True)
        return False, None, " | ".join(attempts)

    def _ui_send_blocker(self) -> str | None:
        """Why pressing Return in Messages can't work right now, or None."""
        if _screen_locked():
            return "the Mac's screen is locked, so the bridge can't press Send in Messages"
        rc, out, err = self._osascript_out('tell application "System Events" to get UI elements enabled', timeout=4)
        if rc != 0 and "did not respond" in err:
            return ("the bridge's python isn't allowed to control System Events yet (an unanswered permission "
                    "prompt on the Mac; or System Settings > Privacy & Security > Automation > python3.14 > "
                    "System Events)")
        if rc != 0:
            return f"System Events refused the bridge: {err[:160]}"
        if out.strip() != "true":
            return ("the bridge's python lacks Accessibility (System Settings > Privacy & Security > "
                    "Accessibility: add and enable python3.14 from the bridge's runtime/bin)")
        return None

    @staticmethod
    def _osascript_out(script: str, timeout: float) -> tuple[int, str, str]:
        """Run an AppleScript; (returncode, stdout, stderr), never raising."""
        try:
            res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 1, "", f"Messages did not respond within {timeout:.0f}s"
        except OSError as e:
            return 1, "", f"could not run osascript: {e}"
        return res.returncode, res.stdout, res.stderr.strip() or (
            f"osascript exited {res.returncode}" if res.returncode else "")

    @staticmethod
    def _osascript(script: str, timeout: float, env: dict | None = None) -> tuple[int, str]:
        """Run an AppleScript; (returncode, stderr). A hang or a missing
        osascript is a failure with a reason, never an exception: an uncaught
        TimeoutExpired here used to close the page's connection silently."""
        try:
            res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True,
                                 timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return 1, f"Messages did not respond within {timeout:.0f}s"
        except OSError as e:
            return 1, f"could not run osascript: {e}"
        return res.returncode, res.stderr.strip() or (f"osascript exited {res.returncode}" if res.returncode else "")

    @staticmethod
    def _wait_for_group(db_path: str, recipients: list[str], since_rowid: int,
                        timeout: float = 6.0) -> str | None:
        """The group (exactly `recipients`) that got a message from us after
        `since_rowid`, polling chat.db until `timeout`; None if none did."""
        deadline = time.time() + timeout
        while True:
            found = _group_sent_since(db_path, recipients, since_rowid)
            if found or time.time() >= deadline:
                return found
            time.sleep(0.5)

    def _run_applescript(self, script: str, env_text: str | None = None, env_file: str | None = None) -> bool:
        env = os.environ.copy()
        if env_text is not None:
            env["IMSG_TEXT"] = env_text
        if env_file is not None:
            env["IMSG_FILE"] = env_file
        try:
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=10,
                env=env,
            )
        except subprocess.TimeoutExpired:
            self.last_error = "Messages did not respond within 10s"
            print(f"AppleScript error: {self.last_error}", flush=True)
            return False
        except OSError as e:
            self.last_error = f"could not run osascript: {e}"
            print(f"AppleScript error: {self.last_error}", flush=True)
            return False
        # Verbose diagnostics for attachment-send debugging (rc is unreliable —
        # see apple/imessage-attachment-debugging skill).
        if env_file is not None:
            exists = os.path.isfile(env_file)
            print(f"[IMSG-DIAG] file-send rc={result.returncode} "
                  f"file={env_file!r} exists={exists} "
                  f"stdout={result.stdout.strip()!r} stderr={result.stderr.strip()!r}",
                  flush=True)
        if result.returncode != 0:
            self.last_error = result.stderr.strip()[:300] or f"osascript exited {result.returncode}"
            print(f"AppleScript error: {result.stderr.strip()}", flush=True)
            return False
        return True
