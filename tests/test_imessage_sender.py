import os
from unittest.mock import patch, MagicMock

from imessage_sender import IMessageSender, _validate_identifier


class TestValidateIdentifier:
    def test_valid_phone(self):
        assert _validate_identifier("+15551234567", 45) is True

    def test_valid_email(self):
        assert _validate_identifier("user@example.com", 45) is True

    def test_valid_group_id_hex(self):
        assert _validate_identifier("d720dea5fcf64c33975a748ef6410622", 43) is True

    def test_valid_group_id_chat_prefix(self):
        assert _validate_identifier("chat242846992434562406", 43) is True

    def test_invalid_injection_buddy(self):
        assert _validate_identifier('" of targetService\ndo shell script "evil', 45) is False

    def test_invalid_injection_group(self):
        assert _validate_identifier("abc;do shell script", 43) is False

    def test_empty(self):
        assert _validate_identifier("", 45) is False

    def test_spaces_rejected(self):
        assert _validate_identifier("hello world", 45) is False


@patch("imessage_sender.subprocess.run")
def test_send_text_1on1(mock_run):
    mock_run.return_value = MagicMock(returncode=0)
    sender = IMessageSender()
    result = sender.send_text("+15551234567", 45, "Hello there")
    assert result is True
    script = mock_run.call_args[0][0][2]
    # Addressed via `participant of service`, not the legacy `buddy` form
    # (which fails for SMS-only numbers on macOS 26).
    assert 'participant "+15551234567" of targetService' in script
    assert "service type = iMessage" in script
    # Text passed via env var, not in script
    assert "IMSG_TEXT" in script
    env = mock_run.call_args[1]["env"]
    assert env["IMSG_TEXT"] == "Hello there"


@patch("imessage_sender.subprocess.run")
def test_send_text_1on1_sms(mock_run):
    """SMS-only recipients must be addressed on the SMS service."""
    mock_run.return_value = MagicMock(returncode=0)
    sender = IMessageSender()
    result = sender.send_text("+13135450117", 45, "hi", service="SMS")
    assert result is True
    script = mock_run.call_args[0][0][2]
    assert "service type = SMS" in script
    assert 'participant "+13135450117" of targetService' in script
    assert "buddy" not in script


@patch("imessage_sender.subprocess.run")
def test_send_text_unknown_service_defaults_imessage(mock_run):
    mock_run.return_value = MagicMock(returncode=0)
    sender = IMessageSender()
    sender.send_text("+15551234567", 45, "hi", service="bogus")
    script = mock_run.call_args[0][0][2]
    assert "service type = iMessage" in script


@patch("imessage_sender.subprocess.run")
def test_send_text_group(mock_run):
    mock_run.return_value = MagicMock(returncode=0)
    sender = IMessageSender()
    result = sender.send_text("abc123def456", 43, "Hi group")
    assert result is True
    script = mock_run.call_args[0][0][2]
    assert 'chat id "any;+;abc123def456"' in script
    env = mock_run.call_args[1]["env"]
    assert env["IMSG_TEXT"] == "Hi group"


@patch("imessage_sender.subprocess.run")
def test_send_text_injection_safe(mock_run):
    """Text with quotes/special chars is safe because it's passed via env var."""
    mock_run.return_value = MagicMock(returncode=0)
    sender = IMessageSender()
    sender.send_text("+15551234567", 45, 'He said "hello" and \\backslash')
    env = mock_run.call_args[1]["env"]
    assert env["IMSG_TEXT"] == 'He said "hello" and \\backslash'
    # The actual script should NOT contain the message text
    script = mock_run.call_args[0][0][2]
    assert "hello" not in script


@patch("imessage_sender.subprocess.run")
def test_send_text_injection_blocked(mock_run):
    """Malicious chat_identifier should be rejected before reaching osascript."""
    sender = IMessageSender()
    result = sender.send_text('" ; do shell script "evil"', 45, "test")
    assert result is False
    mock_run.assert_not_called()


@patch("imessage_sender.subprocess.run")
def test_send_file_1on1(mock_run):
    mock_run.return_value = MagicMock(returncode=0)
    sender = IMessageSender()
    result = sender.send_file("+15551234567", 45, "/tmp/photo.jpg")
    assert result is True
    script = mock_run.call_args[0][0][2]
    # File path MUST be a compile-time literal (macOS 26 drops the attachment
    # otherwise — see _as_str), and the recipient is addressed via participant.
    assert 'POSIX file "/tmp/photo.jpg"' in script
    assert 'participant "+15551234567" of targetService' in script
    assert "service type = iMessage" in script


@patch("imessage_sender.subprocess.run")
def test_send_file_group(mock_run):
    mock_run.return_value = MagicMock(returncode=0)
    sender = IMessageSender()
    result = sender.send_file("abc999", 43, "/tmp/doc.pdf")
    assert result is True
    script = mock_run.call_args[0][0][2]
    # File path is a compile-time literal (see test_send_file_1on1).
    assert 'POSIX file "/tmp/doc.pdf"' in script
    assert 'chat id "any;+;abc999"' in script


@patch("imessage_sender.subprocess.run")
def test_send_file_path_injection_blocked(mock_run):
    """Malicious file paths must not escape the AppleScript string."""
    mock_run.return_value = MagicMock(returncode=0)
    sender = IMessageSender()
    evil = '/tmp/x.jpg" & do shell script "touch /tmp/pwn" & "'
    result = sender.send_file("+15551234567", 45, evil)
    assert result is True
    script = mock_run.call_args[0][0][2]
    # The raw (unescaped) payload must not appear — quotes are backslash-escaped
    # so the injection stays inside the AppleScript string literal.
    assert evil not in script
    assert '\\"' in script


@patch("imessage_sender.subprocess.run")
def test_send_returns_false_on_error(mock_run):
    mock_run.return_value = MagicMock(returncode=1, stderr="error msg")
    sender = IMessageSender()
    result = sender.send_text("+15551234567", 45, "test")
    assert result is False


@patch("imessage_sender.subprocess.run")
def test_applescript_called_with_timeout(mock_run):
    mock_run.return_value = MagicMock(returncode=0)
    sender = IMessageSender()
    sender.send_text("+15551234567", 45, "test")
    assert mock_run.call_args[1]["timeout"] == 10


@patch("imessage_sender.subprocess.run")
def test_send_text_failure_records_error(mock_run):
    mock_run.return_value = MagicMock(returncode=1, stderr="execution error: Messages got an error (-1700)", stdout="")
    sender = IMessageSender()
    assert sender.send_text("+15551234567", 45, "hi", service="SMS") is False
    assert "-1700" in sender.last_error


@patch("imessage_sender.subprocess.run")
def test_send_text_falls_back_to_chat_guid(mock_run):
    """If addressing the participant fails, retry via the existing thread's chat id."""
    mock_run.side_effect = [MagicMock(returncode=1, stderr="bad service", stdout=""),
                            MagicMock(returncode=0, stderr="", stdout="")]
    sender = IMessageSender()
    assert sender.send_text("+15551234567", 45, "hi", service="RCS", chat_guids=["RCS;-;+15551234567"]) is True
    script = mock_run.call_args_list[1][0][0][2]
    assert 'chat id "RCS;-;+15551234567"' in script
    assert mock_run.call_args_list[1][1]["env"]["IMSG_TEXT"] == "hi"


@patch("imessage_sender.subprocess.run")
def test_send_text_fallback_failure_reports_both(mock_run):
    mock_run.side_effect = [MagicMock(returncode=1, stderr="first", stdout=""),
                            MagicMock(returncode=1, stderr="second", stdout="")]
    sender = IMessageSender()
    assert sender.send_text("+15551234567", 45, "hi", chat_guids=["SMS;-;+15551234567"]) is False
    assert "first" in sender.last_error and "second" in sender.last_error


@patch("imessage_sender.subprocess.run")
def test_send_text_rejects_malformed_chat_guid(mock_run):
    mock_run.return_value = MagicMock(returncode=1, stderr="nope", stdout="")
    sender = IMessageSender()
    assert sender.send_text("+15551234567", 45, "hi", chat_guids=['x" & do shell script "evil']) is False
    assert mock_run.call_count == 1  # no fallback attempted


@patch("imessage_sender.subprocess.run")
def test_send_text_timeout_is_a_failure(mock_run):
    import subprocess
    mock_run.side_effect = subprocess.TimeoutExpired("osascript", 10)
    sender = IMessageSender()
    assert sender.send_text("+15551234567", 45, "hi") is False
    assert "did not respond" in sender.last_error


def test_failed_staging_leaves_nothing_behind(_no_real_staging):
    from imessage_sender import _stage_for_applescript
    assert _stage_for_applescript("/nonexistent/photo.jpg") == "/nonexistent/photo.jpg"
    assert os.listdir(_no_real_staging) == []


_NOT_FOUND = ("51:88: execution error: Messages got an error: "
              "Can’t get chat id \"any;+;chat81402983115552777\". (-1728)")


@patch("imessage_sender.subprocess.run")
def test_group_send_uses_chat_db_guid_first(mock_run):
    """A group stored as "iMessage;+;chat…" must be addressed by that guid, not "any;+;"."""
    mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
    sender = IMessageSender()
    assert sender.send_text("chat81402983115552777", 43, "hi",
                            chat_guids=["iMessage;+;chat81402983115552777"]) is True
    assert mock_run.call_count == 1
    assert 'chat id "iMessage;+;chat81402983115552777"' in mock_run.call_args[0][0][2]


@patch("imessage_sender.subprocess.run")
def test_group_send_tries_prefixes_after_not_found(mock_run):
    """-1728 (chat not found) moves on to the next guid form."""
    mock_run.side_effect = [MagicMock(returncode=1, stderr=_NOT_FOUND, stdout=""),
                            MagicMock(returncode=0, stderr="", stdout="")]
    sender = IMessageSender()
    assert sender.send_text("chat81402983115552777", 43, "hi") is True
    scripts = [c[0][0][2] for c in mock_run.call_args_list]
    assert 'chat id "any;+;chat81402983115552777"' in scripts[0]
    assert 'chat id "iMessage;+;chat81402983115552777"' in scripts[1]


@patch("imessage_sender.subprocess.run")
def test_group_send_stops_on_other_errors(mock_run):
    """Any error other than not-found might mean it sent; never retry and double it."""
    mock_run.return_value = MagicMock(returncode=1, stderr="Messages got an error (-1708)", stdout="")
    sender = IMessageSender()
    assert sender.send_text("chat123abc", 43, "hi") is False
    assert mock_run.call_count == 1


@patch("imessage_sender.subprocess.run")
def test_group_send_all_not_found(mock_run):
    mock_run.return_value = MagicMock(returncode=1, stderr=_NOT_FOUND, stdout="")
    sender = IMessageSender()
    assert sender.send_text("chat81402983115552777", 43, "hi") is False
    assert mock_run.call_count == 4  # any / iMessage / SMS / RCS
    # Still carries -1728 (so the caller may start a new group) and says why.
    assert "-1728" in sender.last_error and "220 most recently active" in sender.last_error


# --- finding the group in Messages by its members --------------------------

_A, _B = "+16507041941", "+19703765620"
_LISTING = ("any;-;+16507041941\t+16507041941\n"
            "any;+;chat1\t+16507041941,+15551112222\n"
            "any;+;chat2\t+16507041941,+19703765620,+15551112222\n"
            "any;+;61c23f84147b492cb301016afd35fd89\t+16507041941, +19703765620\n")


def test_find_loaded_groups_matches_exact_members_only():
    with patch("imessage_sender.subprocess.run",
               return_value=MagicMock(returncode=0, stdout=_LISTING, stderr="")) as run:
        assert IMessageSender().find_loaded_groups(["16507041941", _B]) == [
            "any;+;61c23f84147b492cb301016afd35fd89"]
    # One script for the whole list, not one Apple event per chat.
    assert run.call_count == 1 and "every chat" in run.call_args[0][0][2]


def test_find_loaded_groups_ignores_unsafe_ids():
    listing = 'x" & do shell script "evil;+;y\t+16507041941,+19703765620\n'
    with patch("imessage_sender.subprocess.run", return_value=MagicMock(returncode=0, stdout=listing, stderr="")):
        assert IMessageSender().find_loaded_groups([_A, _B]) == []


@patch("imessage_sender.subprocess.run")
def test_group_send_finds_group_by_members(mock_run):
    """chat.db's id is unknown to Messages, but Messages has the same people
    under another id: send there, once, and say where it went."""
    nf = MagicMock(returncode=1, stderr=_NOT_FOUND, stdout="")
    mock_run.side_effect = [nf, nf, nf, nf,
                            MagicMock(returncode=0, stdout=_LISTING, stderr=""),
                            MagicMock(returncode=0, stdout="", stderr="")]
    sender = IMessageSender()
    assert sender.send_text("chat81402983115552777", 43, "hi", members=[_A, _B]) is True
    assert mock_run.call_count == 6
    assert 'chat id "any;+;61c23f84147b492cb301016afd35fd89"' in mock_run.call_args[0][0][2]
    assert sender.sent_to == "61c23f84147b492cb301016afd35fd89"


@patch("imessage_sender.subprocess.run")
def test_group_send_by_members_never_retries(mock_run):
    nf = MagicMock(returncode=1, stderr=_NOT_FOUND, stdout="")
    listing = _LISTING + "any;+;chat3\t+16507041941,+19703765620\n"
    mock_run.side_effect = [nf, nf, nf, nf,
                            MagicMock(returncode=0, stdout=listing, stderr=""),
                            MagicMock(returncode=1, stdout="", stderr="Messages got an error (-1708)")]
    sender = IMessageSender()
    assert sender.send_text("chat81402983115552777", 43, "hi", members=[_A, _B]) is False
    assert mock_run.call_count == 6  # one send to the match, no second match tried
    assert "-1708" in sender.last_error and sender.sent_to is None


@patch("imessage_sender.subprocess.run")
def test_group_send_no_member_lookup_after_other_error(mock_run):
    mock_run.return_value = MagicMock(returncode=1, stderr="Messages did not respond (-1712)", stdout="")
    sender = IMessageSender()
    assert sender.send_text("chat123abc", 43, "hi", members=[_A, _B]) is False
    assert mock_run.call_count == 1


@patch("imessage_sender.subprocess.run")
def test_group_send_no_match_explains(mock_run):
    nf = MagicMock(returncode=1, stderr=_NOT_FOUND, stdout="")
    mock_run.side_effect = [nf, nf, nf, nf, MagicMock(returncode=0, stdout="any;+;chat1\t+1555\n", stderr="")]
    sender = IMessageSender()
    assert sender.send_text("chat81402983115552777", 43, "hi", members=[_A, _B]) is False
    assert "-1728" in sender.last_error and "phone" in sender.last_error


# --- starting a new group ---------------------------------------------------

def _chat_db(tmp_path, groups):
    """A minimal chat.db: groups = {chat_identifier: (members, [is_from_me rows])}."""
    import sqlite3
    db = str(tmp_path / "chat.db")
    c = sqlite3.connect(db)
    c.executescript("""
        CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, chat_identifier TEXT, style INTEGER);
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
        CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
        CREATE TABLE message (ROWID INTEGER PRIMARY KEY, is_from_me INTEGER, text TEXT);
        CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
    """)
    for ident, (members, msgs) in groups.items():
        cid = c.execute("INSERT INTO chat (chat_identifier, style) VALUES (?, 43)", (ident,)).lastrowid
        for m in members:
            hid = c.execute("INSERT INTO handle (id) VALUES (?)", (m,)).lastrowid
            c.execute("INSERT INTO chat_handle_join VALUES (?, ?)", (cid, hid))
        for from_me in msgs:
            mid = c.execute("INSERT INTO message (is_from_me, text) VALUES (?, 'x')", (from_me,)).lastrowid
            c.execute("INSERT INTO chat_message_join VALUES (?, ?)", (cid, mid))
    c.commit(); c.close()
    return db


def _add_sent(db, ident):
    import sqlite3
    c = sqlite3.connect(db)
    cid = c.execute("SELECT ROWID FROM chat WHERE chat_identifier=?", (ident,)).fetchone()[0]
    mid = c.execute("INSERT INTO message (is_from_me, text) VALUES (1, 'hi')").lastrowid
    c.execute("INSERT INTO chat_message_join VALUES (?, ?)", (cid, mid))
    c.commit(); c.close()


def test_group_sent_since_counts_a_reused_old_group(tmp_path):
    """Messages may put the message in the old group with the same people;
    that is a successful send, not a failure to retry."""
    from imessage_sender import _group_sent_since, _latest_rowid
    db = _chat_db(tmp_path, {"chatOLD": ([_A, _B], [1, 0]), "chatOTHER": ([_A], [1])})
    since = _latest_rowid(db)
    assert _group_sent_since(db, [_A, _B], since) is None
    _add_sent(db, "chatOTHER")
    assert _group_sent_since(db, [_A, _B], since) is None
    _add_sent(db, "chatOLD")
    assert _group_sent_since(db, ["16507041941", _B], since) == "chatOLD"


@patch("imessage_sender._messages_can_make_chats", return_value=False)
@patch("imessage_sender.IMessageSender._ui_send_blocker",
       return_value="the bridge's python isn't allowed to control System Events yet")
@patch("imessage_sender.subprocess.run")
def test_create_group_missing_permission_fails_fast(mock_run, _blocker, _can, tmp_path):
    """No System Events/Accessibility: say which, without opening a draft or pressing Return."""
    db = _chat_db(tmp_path, {})
    ok, chat_id, err = IMessageSender().create_group_and_send([_A, _B], "hi", db)
    assert (ok, chat_id) == (False, None)
    assert "System Events" in err and "no scripting command" in err
    mock_run.assert_not_called()


@patch("imessage_sender._messages_can_make_chats", return_value=False)
@patch("imessage_sender.IMessageSender._ui_send_blocker", return_value=None)
def test_create_group_compose_hang_but_sent_is_success(_blocker, _can, tmp_path):
    """The compose script timing out after Return was pressed must not read as
    a failure (the page would offer a resend and double the message)."""
    import subprocess
    db = _chat_db(tmp_path, {"chatOLD": ([_A, _B], [1])})
    def run(*a, **k):
        _add_sent(db, "chatOLD")
        raise subprocess.TimeoutExpired("osascript", 20)
    with patch("imessage_sender.subprocess.run", side_effect=run):
        ok, chat_id, err = IMessageSender().create_group_and_send([_A, _B], "hi", db, exclude="chatOLD")
    assert (ok, chat_id) == (True, "chatOLD")


@patch("imessage_sender._messages_can_make_chats", return_value=True)
@patch("imessage_sender.subprocess.run")
def test_create_group_make_chat_timeout_never_falls_through(mock_run, _can, tmp_path):
    """A hung `make new text chat` may still send: report it, don't also try
    the compose window."""
    import subprocess
    mock_run.side_effect = subprocess.TimeoutExpired("osascript", 15)
    db = _chat_db(tmp_path, {})
    with patch("imessage_sender.IMessageSender._wait_for_group", return_value=None):
        ok, chat_id, err = IMessageSender().create_group_and_send([_A, _B], "hi", db)
    assert ok is False and chat_id is None and "did not respond" in err
    assert mock_run.call_count == 1


def test_ui_send_blocker_reasons():
    s = IMessageSender()
    with patch("imessage_sender._screen_locked", return_value=True):
        assert "locked" in s._ui_send_blocker()
    with patch("imessage_sender._screen_locked", return_value=False):
        with patch.object(IMessageSender, "_osascript_out", return_value=(1, "", "Messages did not respond within 4s")):
            assert "System Events" in s._ui_send_blocker()
        with patch.object(IMessageSender, "_osascript_out", return_value=(0, "false\n", "")):
            assert "Accessibility" in s._ui_send_blocker()
        with patch.object(IMessageSender, "_osascript_out", return_value=(0, "true\n", "")):
            assert s._ui_send_blocker() is None


def test_messages_sdef_check(tmp_path):
    import imessage_sender
    f = tmp_path / "m.sdef"
    f.write_text('<class name="chat" code="imct">')
    with patch.object(imessage_sender, "_MESSAGES_SDEF", str(f)):
        assert imessage_sender._messages_can_make_chats() is False
    f.write_text('<class name="text chat" code="imct">')
    with patch.object(imessage_sender, "_MESSAGES_SDEF", str(f)):
        assert imessage_sender._messages_can_make_chats() is True
