"""Tests to fill coverage gaps across the codebase."""
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app_core import AppCore
from config import AppConfig, Config, IMessageConfig, WebConfig
from imessage_reader import APPLE_EPOCH_OFFSET
from models import ChatAttachment, ChatMessage


def _make_config(tmp_path):
    return Config(
        imessage=IMessageConfig(db_path=str(tmp_path / "chat.db"), poll_interval_seconds=1),
        app=AppConfig(state_db=str(tmp_path / "bridge.db"), temp_dir=str(tmp_path / "tmp")),
        web=WebConfig(password="testpass"),
    )


def _create_test_chatdb(path):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
        CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, guid TEXT, chat_identifier TEXT, display_name TEXT, style INTEGER, service_name TEXT);
        CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
        CREATE TABLE message (
            ROWID INTEGER PRIMARY KEY, guid TEXT, text TEXT, is_from_me INTEGER DEFAULT 0,
            date INTEGER, handle_id INTEGER, cache_has_attachments INTEGER DEFAULT 0,
            item_type INTEGER DEFAULT 0, associated_message_type INTEGER DEFAULT 0,
            associated_message_guid TEXT, service TEXT, was_delivered_quietly INTEGER DEFAULT 0,
            attributedBody BLOB, date_delivered INTEGER DEFAULT 0, date_read INTEGER DEFAULT 0,
            thread_originator_guid TEXT, is_read INTEGER DEFAULT 0, error INTEGER DEFAULT 0,
            is_sent INTEGER DEFAULT 0, is_delivered INTEGER DEFAULT 0
        );
        CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
        CREATE TABLE attachment (
            ROWID INTEGER PRIMARY KEY, filename TEXT, mime_type TEXT,
            transfer_name TEXT, total_bytes INTEGER
        );
        CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER);

        INSERT INTO handle (ROWID, id) VALUES (1, '+15551234567');
        INSERT INTO handle (ROWID, id) VALUES (2, '+15559876543');
        INSERT INTO chat (ROWID, chat_identifier, display_name, style) VALUES (1, '+15551234567', 'John', 45);
        INSERT INTO chat (ROWID, chat_identifier, display_name, style) VALUES (2, 'chat123', 'Group', 43);
        INSERT INTO chat_handle_join (chat_id, handle_id) VALUES (2, 1);
        INSERT INTO chat_handle_join (chat_id, handle_id) VALUES (2, 2);
    """)
    apple_ns = (1704067200 - APPLE_EPOCH_OFFSET) * 1_000_000_000
    for i in range(1, 4):
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, associated_message_type) "
            "VALUES (?, ?, ?, ?, ?, 1, 0, 0)",
            (i, f"guid-{i}", f"msg {i}", i % 2, apple_ns + i * 1_000_000_000),
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, ?)", (i,))
    conn.commit()
    conn.close()
    return path


# --- _sanitize tests ---

class TestSanitize:
    def test_sanitize_string(self):
        from web_server import _sanitize
        assert _sanitize("hello") == "hello"

    def test_sanitize_dict(self):
        from web_server import _sanitize
        result = _sanitize({"key": "value", "num": 42})
        assert result == {"key": "value", "num": 42}

    def test_sanitize_list(self):
        from web_server import _sanitize
        result = _sanitize(["a", "b", 3])
        assert result == ["a", "b", 3]

    def test_sanitize_nested(self):
        from web_server import _sanitize
        result = _sanitize({"msgs": [{"text": "hi"}, {"text": "bye"}]})
        assert result == {"msgs": [{"text": "hi"}, {"text": "bye"}]}

    def test_sanitize_passthrough(self):
        from web_server import _sanitize
        assert _sanitize(42) == 42
        assert _sanitize(None) is None
        assert _sanitize(True) is True


# --- Session management tests ---

class TestSessionManagement:
    def test_init_session_db(self, tmp_path):
        from web_server import _init_session_db, _session_db
        db_path = str(tmp_path / "sessions.db")
        _init_session_db(db_path)
        from web_server import _session_db
        assert _session_db is not None
        # Table should exist
        row = _session_db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone()
        assert row is not None

    def test_create_and_validate_session(self, tmp_path):
        from web_server import _init_session_db, _create_session, _valid_session
        _init_session_db(str(tmp_path / "sessions.db"))
        token = _create_session()
        assert isinstance(token, str)
        assert len(token) > 20
        assert _valid_session(token) is True

    def test_invalid_session(self, tmp_path):
        from web_server import _init_session_db, _valid_session
        _init_session_db(str(tmp_path / "sessions.db"))
        assert _valid_session("bogus-token") is False
        assert _valid_session(None) is False
        assert _valid_session("") is False

    def test_expired_session(self, tmp_path):
        from web_server import _init_session_db, _valid_session, _session_db, _token_key
        _init_session_db(str(tmp_path / "sessions.db"))
        # Insert already-expired session
        _session_db.execute("INSERT INTO sessions (token, expiry) VALUES (?, ?)", (_token_key("expired-tok"), time.time() - 1))
        _session_db.commit()
        assert _valid_session("expired-tok") is False


# --- _extract_custom_emoji tests ---

class TestExtractCustomEmoji:
    def test_extract_emoji_from_text(self):
        from web_server import _extract_custom_emoji
        assert _extract_custom_emoji("Reacted 🔥 to hello", None) == "🔥"

    def test_extract_emoji_no_match(self):
        from web_server import _extract_custom_emoji
        assert _extract_custom_emoji("Just a normal message", None) is None

    def test_extract_emoji_none_inputs(self):
        from web_server import _extract_custom_emoji
        assert _extract_custom_emoji(None, None) is None


# --- _register_attachment / _prune_attachments tests ---

class TestAttachmentRegistry:
    def test_register_attachment(self, tmp_path):
        from web_server import _register_attachment, _attachment_registry
        f = tmp_path / "test.jpg"
        f.write_bytes(b"fake")
        url = _register_attachment(str(f))
        assert url is not None
        assert url.startswith("/api/attachments/")
        assert "test.jpg" in url

    def test_register_nonexistent_attachment(self):
        from web_server import _register_attachment
        assert _register_attachment("/nonexistent/file.jpg") is None
        assert _register_attachment(None) is None
        assert _register_attachment("") is None

    def test_prune_attachments(self, tmp_path):
        from web_server import _attachment_registry, _prune_attachments
        # Add an expired entry
        _attachment_registry["old-token"] = ("/some/file.jpg", time.time() - 7200)
        _prune_attachments()
        assert "old-token" not in _attachment_registry


# --- _get_known_chat_identifiers tests ---

class TestKnownChatIdentifiers:
    def test_get_known_chats(self, tmp_path):
        from web_server import _get_known_chat_identifiers
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        chats = _get_known_chat_identifiers(db_path)
        assert "+15551234567" in chats
        assert "chat123" in chats


# --- Reactions tests ---

class TestReactions:
    def _create_db_with_reactions(self, path):
        db_path = _create_test_chatdb(path)
        conn = sqlite3.connect(db_path)
        # Add a heart reaction to guid-1
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, "
            "associated_message_type, associated_message_guid) "
            "VALUES (100, 'react-1', '', 0, 0, 1, 0, 2000, 'p:0/guid-1')"
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 100)")
        # Add a thumbs up reaction to guid-1
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, "
            "associated_message_type, associated_message_guid) "
            "VALUES (101, 'react-2', '', 1, 0, 1, 0, 2001, 'p:0/guid-1')"
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 101)")
        conn.commit()
        conn.close()
        return db_path

    def test_reactions_loaded(self, tmp_path):
        from web_server import _get_reactions_for_messages
        db_path = self._create_db_with_reactions(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        reactions = _get_reactions_for_messages(conn, "+15551234567")
        conn.close()
        assert "guid-1" in reactions
        assert len(reactions["guid-1"]) == 2

    def test_reaction_removal(self, tmp_path):
        from web_server import _get_reactions_for_messages
        db_path = self._create_db_with_reactions(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(db_path)
        # Remove the heart reaction (3000 removes 2000)
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, "
            "associated_message_type, associated_message_guid) "
            "VALUES (102, 'react-3', '', 0, 0, 1, 0, 3000, 'p:0/guid-1')"
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 102)")
        conn.commit()
        conn.close()
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        reactions = _get_reactions_for_messages(conn, "+15551234567")
        conn.close()
        # Heart removed, only thumbs up remains
        assert len(reactions["guid-1"]) == 1
        # Thumbs up is the only one left (heart was removed)
        assert reactions["guid-1"][0]["is_from_me"] is True

    def test_custom_emoji_reaction(self, tmp_path):
        from web_server import _get_reactions_for_messages
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, "
            "associated_message_type, associated_message_guid) "
            "VALUES (103, 'react-4', 'Reacted 🔥 to hello', 0, 0, 1, 0, 2006, 'p:0/guid-1')"
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 103)")
        conn.commit()
        conn.close()
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        reactions = _get_reactions_for_messages(conn, "+15551234567")
        conn.close()
        assert "guid-1" in reactions
        assert reactions["guid-1"][0]["emoji"] == "🔥"


# --- Attachment retrieval tests ---

class TestGetAttachmentsForMessage:
    def test_get_attachments(self, tmp_path):
        from web_server import _get_attachments_for_message
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        # Add an attachment
        photo = tmp_path / "photo.jpg"
        photo.write_bytes(b"\xff\xd8")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO attachment (ROWID, filename, mime_type, transfer_name, total_bytes) "
            "VALUES (1, ?, 'image/jpeg', 'photo.jpg', 1024)", (str(photo),)
        )
        conn.execute("INSERT INTO message_attachment_join (message_id, attachment_id) VALUES (1, 1)")
        conn.commit()
        conn.row_factory = sqlite3.Row
        atts = _get_attachments_for_message(conn, 1)
        conn.close()
        assert len(atts) == 1
        assert atts[0]["transfer_name"] == "photo.jpg"
        assert atts[0]["url"].startswith("/api/attachments/")

    def test_no_attachments(self, tmp_path):
        from web_server import _get_attachments_for_message
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        atts = _get_attachments_for_message(conn, 999)
        conn.close()
        assert atts == []


# --- Reply/thread tests ---

class TestReplyToMessages:
    def test_reply_included_in_messages(self, tmp_path):
        from web_server import get_chat_messages
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(db_path)
        apple_ns = (1704067200 - APPLE_EPOCH_OFFSET) * 1_000_000_000
        # Add a reply to guid-1
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, "
            "associated_message_type, thread_originator_guid) "
            "VALUES (10, 'reply-1', 'replying here', 0, ?, 1, 0, 0, 'guid-1')",
            (apple_ns + 10 * 1_000_000_000,)
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 10)")
        conn.commit()
        conn.close()
        messages = get_chat_messages(db_path, "+15551234567", {})
        reply_msg = [m for m in messages if m["text"] == "replying here"][0]
        assert reply_msg["reply_to"] is not None
        assert reply_msg["reply_to"]["text"] == "msg 1"


# --- StatusPoller tests ---

class TestStatusPoller:
    @pytest.mark.asyncio
    async def test_status_changes_broadcast(self, tmp_path):
        from web_server import StatusPoller, ConnectionManager
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        # Set date_delivered on a sent message
        conn = sqlite3.connect(db_path)
        apple_ns = (1704067200 - APPLE_EPOCH_OFFSET) * 1_000_000_000
        conn.execute("UPDATE message SET date_delivered = ? WHERE ROWID = 1", (apple_ns,))
        conn.commit()
        conn.close()

        mgr = ConnectionManager()
        poller = StatusPoller(db_path, mgr)

        # First poll populates cache
        await poller._check_status_changes()
        # Now update to read
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE message SET date_read = ? WHERE ROWID = 1", (apple_ns + 1000,))
        conn.commit()
        conn.close()

        ws = AsyncMock()
        await mgr.connect(ws)
        await poller._check_status_changes()
        # Should have broadcast a status update
        assert ws.send_text.called
        data = json.loads(ws.send_text.call_args[0][0])
        assert data["type"] == "status_update"
        assert data["status"] == "read"


# --- Connection limit tests ---

class TestBroadcastIsolation:
    def test_a_stuck_client_does_not_hold_up_the_others(self):
        import asyncio
        from web_server import ConnectionManager

        class Client:
            def __init__(self, hang=False):
                self.hang, self.got, self.closed = hang, [], False

            async def send_text(self, m):
                if self.hang:
                    await asyncio.sleep(3600)
                self.got.append(m)

            async def close(self):
                self.closed = True

        async def run():
            m = ConnectionManager()
            m.SEND_TIMEOUT = 0.05
            good1, stuck, good2 = Client(), Client(hang=True), Client()
            m.active = [good1, stuck, good2]
            started = time.time()
            await m.broadcast({"type": "x"})
            return m, good1, stuck, good2, time.time() - started

        m, good1, stuck, good2, took = asyncio.run(run())
        assert good1.got and good2.got and not stuck.got
        assert stuck not in m.active and stuck.closed and good1 in m.active
        assert took < 1.0


class TestAttachmentLinks:
    def test_link_is_stable_and_survives_a_restart(self, tmp_path):
        import web_server as w
        f = tmp_path / "photo.jpg"
        f.write_bytes(b"x")
        state = str(tmp_path / "state.db")
        old_store, old_secret = w._attachment_store, w._attachment_secret
        try:
            w._init_attachment_store(state)
            url = w._register_attachment(str(f))
            assert w._register_attachment(str(f)) == url            # same file, same link
            token = url.split("/")[3]
            # "Restart": memory is gone, the state DB is reopened.
            w._attachment_registry.pop(token)
            w._attachment_secret = b"\0" * 32
            w._init_attachment_store(state)
            assert w._lookup_attachment(token)[0] == str(f)
            assert w._register_attachment(str(f)) == url            # the secret came back too
            assert w._lookup_attachment("no-such-token") is None
        finally:
            w._attachment_store, w._attachment_secret = old_store, old_secret

    def test_links_differ_per_file_and_expire(self, tmp_path):
        import web_server as w
        a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
        a.write_bytes(b"x"); b.write_bytes(b"y")
        ua, ub = w._register_attachment(str(a)), w._register_attachment(str(b))
        assert ua.split("/")[3] != ub.split("/")[3]
        token = ua.split("/")[3]
        w._attachment_registry[token] = (str(a), time.time() - 2 * w._ATTACHMENT_TTL)
        w._prune_attachments()
        assert token not in w._attachment_registry


class TestFindSentRow:
    """Which chat.db row a send from the page became."""

    def _core(self, tmp_path):
        import sqlite3
        from app_core import AppCore
        db = str(tmp_path / "chat.db")
        c = sqlite3.connect(db)
        c.executescript("""
            CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, chat_identifier TEXT);
            CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
            CREATE TABLE message (ROWID INTEGER PRIMARY KEY, text TEXT, attributedBody BLOB, is_from_me INTEGER,
                error INTEGER DEFAULT 0, is_sent INTEGER DEFAULT 1, is_delivered INTEGER DEFAULT 0,
                date_delivered INTEGER DEFAULT 0, item_type INTEGER DEFAULT 0,
                associated_message_type INTEGER DEFAULT 0, cache_has_attachments INTEGER DEFAULT 0);
            INSERT INTO chat VALUES (1, '+15551234567');
            INSERT INTO message (ROWID, text, is_from_me) VALUES
                (10, 'older', 1), (11, 'from my phone', 1), (12, 'theirs', 0), (13, 'hello  ', 1), (14, 'hello', 1);
            INSERT INTO message (ROWID, text, is_from_me, cache_has_attachments) VALUES (15, NULL, 1, 1);
            INSERT INTO chat_message_join VALUES (1, 10), (1, 11), (1, 12), (1, 13), (1, 14), (1, 15);
        """)
        c.commit(); c.close()
        core = AppCore.__new__(AppCore)
        core.config = MagicMock(); core.config.imessage.db_path = db
        core.reader = MagicMock()
        return core

    def test_matches_by_text_not_by_newest(self, tmp_path):
        core = self._core(tmp_path)
        assert core.find_sent_row("+15551234567", 10)[0] == 15                       # the old rule: newest
        assert core.find_sent_row("+15551234567", 10, text="hello")[0] == 13         # oldest row with that text
        assert core.find_sent_row("+15551234567", 10, text="hello", claimed={13})[0] == 14
        assert core.find_sent_row("+15551234567", 10, text="hello", claimed={13, 14}, strict=True) is None

    def test_no_exact_match(self, tmp_path):
        core = self._core(tmp_path)
        assert core.find_sent_row("+15551234567", 10, text="not there", strict=True) is None
        assert core.find_sent_row("+15551234567", 10, text="not there")[0] == 11     # loose: oldest unclaimed of mine
        assert core.find_sent_row("+15551234567", 10, text="theirs", strict=True) is None   # never an incoming row

    def test_attachment_and_specific_row(self, tmp_path):
        core = self._core(tmp_path)
        assert core.find_sent_row("+15551234567", 10, attachment=True)[0] == 15
        assert core.find_sent_row("+15551234567", 10, rowid=14) == (14, 0, True)
        assert core.find_sent_row("+15551234567", 10, rowid=99) is None


class TestHealthMonitor:
    def test_problem_needs_two_misses_and_clears(self):
        from web_server import HealthMonitor
        core = MagicMock(); core.last_poll_ok = time.time(); core.last_poll_error = ""
        core.sender.check_messages.return_value = (False, "no answer")
        h = HealthMonitor(core, manager=None)
        assert h.check() == []                       # one miss could be a blip
        problems = h.check()
        assert len(problems) == 1 and "isn't answering" in problems[0] and "no answer" in problems[0]
        core.sender.check_messages.return_value = (True, "")
        assert h.check() == []

    def test_unreadable_database_is_a_problem(self):
        from web_server import HealthMonitor
        core = MagicMock(); core.last_poll_ok = time.time() - 120; core.last_poll_error = "database is locked"
        core.sender.check_messages.return_value = (True, "")
        problems = HealthMonitor(core, manager=None).check()
        assert len(problems) == 1 and "database is locked" in problems[0]


class TestConnectionLimits:
    @pytest.mark.asyncio
    async def test_max_connections_rejected(self):
        from web_server import ConnectionManager
        mgr = ConnectionManager(max_connections=2)
        ws1, ws2, ws3 = AsyncMock(), AsyncMock(), AsyncMock()
        assert await mgr.connect(ws1) is True
        assert await mgr.connect(ws2) is True
        assert await mgr.connect(ws3) is False
        ws3.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_disconnect_nonexistent(self):
        from web_server import ConnectionManager
        mgr = ConnectionManager()
        ws = AsyncMock()
        # Should not raise
        mgr.disconnect(ws)


# --- contacts.py tests ---

class TestContacts:
    def test_search_contacts(self):
        from contacts import search_contacts
        contacts = {"5551234567": "John Smith", "5559876543": "Jane Doe", "test@email.com": "Bob Test"}
        results = search_contacts("john", contacts)
        assert len(results) == 1
        assert results[0]["name"] == "John Smith"

    def test_search_contacts_by_identifier(self):
        from contacts import search_contacts
        contacts = {"5551234567": "John Smith"}
        results = search_contacts("555123", contacts)
        assert len(results) == 1

    def test_search_contacts_limit(self):
        from contacts import search_contacts
        contacts = {f"555000{i:04d}": f"Person {i}" for i in range(30)}
        results = search_contacts("Person", contacts, limit=5)
        assert len(results) == 5

    def test_search_contacts_all_identifiers_per_name(self):
        """A contact with multiple identifiers returns one row per identifier,
        phone numbers sorted before emails."""
        from contacts import search_contacts
        contacts = {"5551111111": "John Smith", "john@test.com": "John Smith"}
        results = search_contacts("john", contacts)
        assert len(results) == 2
        assert [r["name"] for r in results] == ["John Smith", "John Smith"]
        # Phone before email
        assert results[0]["identifier"] == "+15551111111"
        assert results[1]["identifier"] == "john@test.com"

    def test_search_contacts_phone_formatting(self):
        from contacts import search_contacts
        contacts = {"5551234567": "John Smith"}
        results = search_contacts("john", contacts)
        assert results[0]["identifier"] == "+15551234567"

    def test_search_contacts_email(self):
        from contacts import search_contacts
        contacts = {"john@test.com": "John Smith"}
        results = search_contacts("john", contacts)
        assert results[0]["identifier"] == "john@test.com"

    def test_resolve_identifier_phone(self):
        from contacts import resolve_identifier
        contacts = {"5551234567": "John"}
        assert resolve_identifier("+15551234567", contacts) == "John"
        assert resolve_identifier("5551234567", contacts) == "John"

    def test_resolve_identifier_email(self):
        from contacts import resolve_identifier
        contacts = {"john@test.com": "John"}
        assert resolve_identifier("john@test.com", contacts) == "John"
        assert resolve_identifier("John@Test.com", contacts) == "John"

    def test_resolve_identifier_unknown(self):
        from contacts import resolve_identifier
        assert resolve_identifier("+15559999999", {}) is None
        assert resolve_identifier("", {}) is None

    def test_get_group_members(self, tmp_path):
        from contacts import get_group_members
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        members = get_group_members(db_path, "chat123")
        assert set(members) == {"+15551234567", "+15559876543"}

    def test_get_group_members_nonexistent(self, tmp_path):
        from contacts import get_group_members
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        members = get_group_members(db_path, "nonexistent")
        assert members == []

    def test_format_name(self):
        from contacts import _format_name
        assert _format_name("John", "Smith") == "John Smith"
        assert _format_name("John", None) == "John"
        assert _format_name(None, "Smith") == "Smith"
        assert _format_name(None, None) == ""

    def test_normalize_phone(self):
        from contacts import _normalize_phone
        assert _normalize_phone("+1 (555) 123-4567") == "5551234567"
        assert _normalize_phone("15551234567") == "5551234567"
        assert _normalize_phone("5551234567") == "5551234567"


# --- AppCore tests ---

class TestAppCoreSend:
    def test_send_text(self, tmp_path):
        config = _make_config(tmp_path)
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        core.sender = MagicMock()
        core.send_to_imessage("+15551234567", 45, text="hello")
        core.sender.send_text.assert_called_once_with("+15551234567", 45, "hello", service=None, chat_guids=[])

    def test_send_text_reports_failure(self, tmp_path):
        config = _make_config(tmp_path)
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        core.sender = MagicMock()
        core.sender.send_text.return_value = False
        core.sender.last_error = "Messages got an error"
        assert core.send_to_imessage("+15551234567", 45, text="hello") == (False, "Messages got an error")

    def test_chat_route_and_sent_row(self, tmp_path):
        config = _make_config(tmp_path)
        _create_test_chatdb(config.imessage.db_path)
        conn = sqlite3.connect(config.imessage.db_path)
        conn.execute("UPDATE chat SET service_name='SMS', guid='SMS;-;+15551234567' WHERE ROWID=1")
        conn.commit()
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        conn.execute("UPDATE chat SET guid='iMessage;+;chat123' WHERE ROWID=2")
        conn.commit()
        assert core._chat_route("+15551234567", 45) == ("SMS", ["SMS;-;+15551234567"])
        assert core._chat_route("chat123", 43) == (None, ["iMessage;+;chat123"])
        before = core.latest_message_rowid()
        assert before == 3
        assert core.find_sent_row("+15551234567", before) is None
        conn.execute("INSERT INTO message (ROWID, text, is_from_me, error) VALUES (4, 'x', 1, 22)")
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 4)")
        conn.commit()
        conn.close()
        assert core.find_sent_row("+15551234567", before) == (4, 22, False)
        # A pending row (no error yet, not sent) isn't settled...
        conn = sqlite3.connect(config.imessage.db_path)
        conn.execute("INSERT INTO message (ROWID, text, is_from_me) VALUES (5, 'y', 1)")
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 5)")
        conn.commit()
        assert core.find_sent_row("+15551234567", 4) == (5, 0, False)
        # ...until Messages marks it sent.
        conn.execute("UPDATE message SET is_sent=1 WHERE ROWID=5")
        conn.commit()
        conn.close()
        assert core.find_sent_row("+15551234567", 4) == (5, 0, True)

    def test_send_file(self, tmp_path):
        config = _make_config(tmp_path)
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        core.sender = MagicMock()
        core.send_to_imessage("+15551234567", 45, file_path="/tmp/photo.jpg")
        core.sender.send_file.assert_called_once_with("+15551234567", 45, "/tmp/photo.jpg", service=None, chat_guids=[])

    @pytest.mark.asyncio
    async def test_poll_loop_handler_error(self, tmp_path):
        config = _make_config(tmp_path)
        with patch("app_core.IMessageReader") as mock_reader:
            core = AppCore(config)

        msg = ChatMessage(
            rowid=1, text="test", is_from_me=False, sender_id="+1",
            chat_identifier="+1", chat_display_name="", chat_style=45,
            timestamp=datetime.now(timezone.utc),
        )
        core.reader = MagicMock()
        core.reader.poll.return_value = [msg]

        handler = AsyncMock()
        handler.forward_to_output.side_effect = Exception("handler broke")
        core.add_handler(handler)

        # Patch sleep to break after one iteration
        call_count = 0
        async def fake_sleep(n):
            nonlocal call_count
            call_count += 1
            if call_count >= 1:
                raise StopIteration()

        with patch("asyncio.sleep", side_effect=fake_sleep):
            try:
                await core.poll_loop()
            except (StopIteration, StopAsyncIteration, RuntimeError):
                pass
        # Handler was called despite error
        handler.forward_to_output.assert_called_once()


# --- Full app endpoint tests ---

class TestAppEndpoints:
    def _make_client(self, tmp_path):
        from web_server import create_app
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        config = Config(
            imessage=IMessageConfig(db_path=db_path),
            app=AppConfig(state_db=str(tmp_path / "state.db"), temp_dir=str(tmp_path / "tmp")),
            web=WebConfig(password="testpass"),
        )
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        app = create_app(core)
        from fastapi.testclient import TestClient
        return TestClient(app), core

    def _login(self, client):
        resp = client.post("/login", data={"password": "testpass"})
        assert resp.status_code == 200  # redirected
        return client.cookies.get("session")

    def test_login_page(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        resp = client.get("/login")
        assert resp.status_code == 200
        assert "iMessage Web Gateway" in resp.text

    def test_login_page_defaults_to_passkey_when_enrolled(self, tmp_path):
        import web_server
        client, _ = self._make_client(tmp_path)
        web_server._session_db.execute(
            "INSERT INTO passkeys (credential_id, public_key, name, created_at) VALUES ('c1', x'00', 'Phone', 0)")
        web_server._session_db.commit()
        resp = client.get("/login")
        assert '<div id="pk-view">' in resp.text
        assert '<form id="pw-form" method="POST" action="/login" hidden>' in resp.text
        assert "Use password instead" in resp.text

    def test_login_page_shows_password_without_passkeys(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        resp = client.get("/login")
        assert '<div id="pk-view" hidden>' in resp.text
        assert '<form id="pw-form" method="POST" action="/login">' in resp.text

    def test_login_failure_reopens_password_form(self, tmp_path):
        import web_server
        client, _ = self._make_client(tmp_path)
        web_server._session_db.execute(
            "INSERT INTO passkeys (credential_id, public_key, name, created_at) VALUES ('c1', x'00', 'Phone', 0)")
        web_server._session_db.commit()
        resp = client.post("/login", data={"password": "wrong"})
        assert '<form id="pw-form" method="POST" action="/login">' in resp.text

    def test_login_success(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        resp = client.post("/login", data={"password": "testpass"}, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/"
        assert "session" in resp.cookies

    def test_login_failure(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        resp = client.post("/login", data={"password": "wrong"})
        assert resp.status_code == 401
        assert "Invalid password" in resp.text

    def test_logout(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        self._login(client)
        resp = client.get("/logout", follow_redirects=False)
        assert resp.status_code == 303
        # Lands on a login page that won't immediately prompt for a passkey again.
        assert resp.headers["location"] == "/login?signedout=1"
        assert "You're signed out" in client.get("/login?signedout=1").text

    def test_login_page_skipped_when_signed_in(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        self._login(client)
        resp = client.get("/login", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/"

    def test_resolve_chat_for_one_person_or_a_group(self, tmp_path):
        """The New Message composer asks where a set of recipients would land."""
        client, core = self._make_client(tmp_path)
        self._login(client)
        conn = sqlite3.connect(core.config.imessage.db_path)
        conn.execute("UPDATE chat SET display_name = '' WHERE chat_identifier = 'chat123'")
        conn.commit()
        conn.close()
        one = client.get("/api/contacts/resolve-chat", params={"identifier": "(555) 123-4567"}).json()
        assert (one["chat_identifier"], one["style"]) == ("+15551234567", 45)
        group = client.get("/api/contacts/resolve-chat",
                           params={"identifier": ["+15551234567", "+15559876543"]}).json()
        assert (group["chat_identifier"], group["style"]) == ("chat123", 43)
        assert "5551234567" in group["display_name"]
        # No group with exactly these people: nothing to show, a new one would start.
        none = client.get("/api/contacts/resolve-chat",
                          params={"identifier": ["+15551234567", "+15550000000"]}).json()
        assert none == {"chat_identifier": None}
        assert client.get("/api/contacts/resolve-chat").json() == {"chat_identifier": None}

    def test_service_worker_not_cached(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        assert client.get("/sw.js").headers["cache-control"] == "no-cache"

    def test_api_session(self, tmp_path):
        """The page's "am I still signed in?" probe: 401 without a session."""
        client, _ = self._make_client(tmp_path)
        assert client.get("/api/session").status_code == 401
        self._login(client)
        body = client.get("/api/session").json()
        assert body["ok"] is True
        assert body["idle_days"] == "30"
        # Bounded by the idle limit (30 days), not the absolute one (90).
        assert 29 * 86400 < body["expires_in"] <= 30 * 86400
        assert body["ends_by"] > time.time() + 89 * 86400

    def test_session_cookie_outlives_idle_limit(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        resp = client.post("/login", data={"password": "testpass"}, follow_redirects=False)
        cookie = resp.headers["set-cookie"]
        assert f"Max-Age={90 * 86400}" in cookie
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie

    def test_session_ends_when_idle_or_past_expiry(self, tmp_path):
        import web_server
        client, _ = self._make_client(tmp_path)
        token = web_server._token_key(self._login(client))
        db = web_server._session_db
        # Used yesterday: still signed in.
        db.execute("UPDATE sessions SET last_seen = ? WHERE token = ?", (time.time() - 86400, token))
        assert client.get("/api/session").status_code == 200
        # Untouched for longer than the idle limit: signed out, row removed.
        db.execute("UPDATE sessions SET last_seen = ? WHERE token = ?", (time.time() - 31 * 86400, token))
        assert client.get("/api/session").status_code == 401
        assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        # In constant use but past the absolute limit: signed out too.
        token = web_server._token_key(self._login(client))
        db.execute("UPDATE sessions SET expiry = ? WHERE token = ?", (time.time() - 1, token))
        assert client.get("/api/session").status_code == 401

    def test_session_limits_come_from_config(self, tmp_path):
        import web_server
        from web_server import create_app
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        config = Config(
            imessage=IMessageConfig(db_path=db_path),
            app=AppConfig(state_db=str(tmp_path / "state.db"), temp_dir=str(tmp_path / "tmp")),
            web=WebConfig(password="testpass", session_idle_days=0.5, session_max_days=2),
        )
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        create_app(core)   # every create_app sets both, so nothing leaks into other tests
        assert (web_server._SESSION_IDLE, web_server._SESSION_TTL) == (43200, 172800)

    def test_unauthenticated_redirect(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        resp = client.get("/", follow_redirects=False)
        assert resp.status_code == 303

    def test_api_chats_unauthenticated(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        resp = client.get("/api/chats")
        assert resp.status_code == 401

    def test_api_chats_authenticated(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        self._login(client)
        resp = client.get("/api/chats")
        assert resp.status_code == 200
        chats = resp.json()
        assert len(chats) >= 1

    def test_contacts_search(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        self._login(client)
        resp = client.get("/api/contacts/search?q=test")
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)

    def test_contacts_search_too_short(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        self._login(client)
        resp = client.get("/api/contacts/search?q=a")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_contacts_status(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        self._login(client)
        resp = client.get("/api/contacts/status")
        assert resp.status_code == 200
        data = resp.json()
        assert "count" in data
        assert "last_sync" in data

    def test_contacts_sync(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        self._login(client)
        resp = client.post("/api/contacts/sync")
        assert resp.status_code == 200
        data = resp.json()
        assert "count" in data

    def test_send_new_message(self, tmp_path):
        client, core = self._make_client(tmp_path)
        self._login(client)
        core.sender = MagicMock()
        core.sender.send_text.return_value = True
        resp = client.post("/api/messages/new", json={"recipients": ["+15551234567"], "text": "hello"})
        assert resp.status_code == 200
        core.sender.send_text.assert_called_once()

    def test_send_new_message_stale_group_starts_new_one(self, tmp_path):
        """chat.db has a group with these members, but Messages can't find it
        (-1728): start a fresh group rather than fail, ignoring the stale one."""
        client, core = self._make_client(tmp_path)
        self._login(client)
        core.sender = MagicMock()
        core.sender.send_text.return_value = False
        core.sender.last_error = 'Can’t get chat id "any;+;chat123". (-1728)'
        core.sender.create_group_and_send.return_value = (True, "chatNEW", "")
        resp = client.post("/api/messages/new",
                           json={"recipients": ["+15551234567", "+15559876543"], "text": "hi both"})
        assert resp.status_code == 200
        assert resp.json()["chat_identifier"] == "chatNEW"
        assert resp.json()["created"] is True
        args, kwargs = core.sender.create_group_and_send.call_args
        assert args[:2] == (["+15551234567", "+15559876543"], "hi both")
        assert kwargs["exclude"] == "chat123"

    def test_send_new_message_group_under_other_id(self, tmp_path):
        client, core = self._make_client(tmp_path)
        self._login(client)
        core.sender = MagicMock()
        core.sender.send_text.return_value = True
        core.sender.sent_to = "chatOTHER"
        resp = client.post("/api/messages/new",
                           json={"recipients": ["+15551234567", "+15559876543"], "text": "hi both"})
        assert resp.status_code == 200
        assert resp.json()["chat_identifier"] == "chatOTHER" and resp.json()["created"] is False
        core.sender.create_group_and_send.assert_not_called()

    def test_send_new_message_group_other_error_is_502(self, tmp_path):
        client, core = self._make_client(tmp_path)
        self._login(client)
        core.sender = MagicMock()
        core.sender.send_text.return_value = False
        core.sender.last_error = "Messages got an error (-1708)"
        resp = client.post("/api/messages/new",
                           json={"recipients": ["+15551234567", "+15559876543"], "text": "hi both"})
        assert resp.status_code == 502
        core.sender.create_group_and_send.assert_not_called()

    def test_client_log_needs_a_session_and_prints_one_clean_line(self, tmp_path, capsys):
        client, _ = self._make_client(tmp_path)
        assert client.post("/api/client-log", json={"msg": "x"}).status_code == 401
        self._login(client)
        resp = client.post("/api/client-log", json={"msg": "stuck on Loading\n[IMSG-SEND] forged", "build": "135",
                                                    "chat": "686336", "online": True, "hidden": False})
        assert resp.status_code == 200
        lines = [l for l in capsys.readouterr().out.splitlines() if "IMSG-PAGE" in l]
        assert len(lines) == 1 and lines[0].startswith("[IMSG-PAGE] build=135") and "stuck on Loading" in lines[0]

    def test_send_new_message_missing_fields(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        self._login(client)
        resp = client.post("/api/messages/new", json={"recipients": [], "text": ""})
        assert resp.status_code == 400

    def test_attachment_404(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        self._login(client)
        resp = client.get("/api/attachments/bogus-token/file.jpg")
        assert resp.status_code == 404

    def test_service_worker(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        resp = client.get("/sw.js")
        assert resp.status_code == 200
        assert "javascript" in resp.headers["content-type"]

    def test_index_authenticated(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        self._login(client)
        resp = client.get("/")
        assert resp.status_code == 200
        assert "iMessage Web Bridge" in resp.text


# --- No-password mode tests ---

# --- Additional web_server coverage ---

class TestSessionExpiry:
    def test_expired_session_cleanup(self, tmp_path):
        """Line 72-74: expired session deletion in _valid_session."""
        import web_server
        web_server._init_session_db(str(tmp_path / "sessions.db"))
        # Insert a session that expired 10 seconds ago
        key = web_server._token_key("exp-tok")
        web_server._session_db.execute("INSERT INTO sessions (token, expiry) VALUES (?, ?)", (key, time.time() - 10))
        web_server._session_db.commit()
        assert web_server._valid_session("exp-tok") is False
        # Should have been deleted
        row = web_server._session_db.execute("SELECT token FROM sessions WHERE token = ?", (key,)).fetchone()
        assert row is None


class TestStatusPollerEdgeCases:
    @pytest.mark.asyncio
    async def test_cache_eviction(self, tmp_path):
        """Lines 158-160: cache eviction when > 100 entries."""
        from web_server import StatusPoller, ConnectionManager
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        mgr = ConnectionManager()
        poller = StatusPoller(db_path, mgr)
        # Fill cache with >100 fake entries
        for i in range(110):
            poller._status_cache[10000 + i] = "sent"
        await poller._check_status_changes()
        # Cache should have been pruned to only contain actual message ROWIDs
        assert len(poller._status_cache) <= 100

    @pytest.mark.asyncio
    async def test_poll_loop_error_handling(self, tmp_path):
        """Lines 113-118: poll_loop catches exceptions."""
        from web_server import StatusPoller, ConnectionManager
        mgr = ConnectionManager()
        poller = StatusPoller("/nonexistent/path.db", mgr)
        call_count = 0
        async def fake_sleep(n):
            nonlocal call_count
            call_count += 1
            if call_count >= 1:
                raise StopAsyncIteration()
        with patch("asyncio.sleep", side_effect=fake_sleep):
            try:
                await poller.poll_loop()
            except (StopAsyncIteration, RuntimeError):
                pass
        # Should have attempted and caught the error without crashing


class TestGetRecentChatsContactResolution:
    def test_group_chat_no_display_name(self, tmp_path):
        """Lines 220-223: group chat with no display_name resolves member names."""
        from web_server import get_recent_chats
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        # Clear group display name
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE chat SET display_name = '' WHERE chat_identifier = 'chat123'")
        # Add messages to the group chat
        apple_ns = (1704067200 - APPLE_EPOCH_OFFSET) * 1_000_000_000
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, associated_message_type) "
            "VALUES (10, 'g-1', 'hi group', 0, ?, 1, 0, 0)", (apple_ns + 100 * 1_000_000_000,)
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (2, 10)")
        conn.commit()
        conn.close()
        contacts = {"5551234567": "John", "5559876543": "Jane"}
        chats = get_recent_chats(db_path, contacts)
        group = [c for c in chats if c["chat_identifier"] == "chat123"][0]
        # Display name should be resolved from members
        assert "John" in group["display_name"]
        assert "Jane" in group["display_name"]

    def test_individual_chat_no_display_name(self, tmp_path):
        """Lines 224-225: individual chat with no display_name resolves from contacts."""
        from web_server import get_recent_chats
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE chat SET display_name = '' WHERE chat_identifier = '+15551234567'")
        conn.commit()
        conn.close()
        contacts = {"5551234567": "John Smith"}
        chats = get_recent_chats(db_path, contacts)
        ind = [c for c in chats if c["chat_identifier"] == "+15551234567"][0]
        assert ind["display_name"] == "John Smith"


class TestQueriesStayCorrectWhenBounded:
    """The message and chat-list queries read a bounded slice of chat.db
    instead of a chat's whole history; these pin what that must not lose."""

    def test_page_finds_reaction_written_before_its_message(self, tmp_path):
        """iCloud-synced history can store a tapback with a LOWER rowid than
        its target; a page still shows it."""
        from web_server import get_chat_messages
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(db_path)
        # Reaction rows 50 and 51 target message 60, which comes later.
        conn.execute("INSERT INTO message (ROWID, guid, text, is_from_me, date, item_type, associated_message_type) "
                     "VALUES (60, 'late-target', 'target', 0, 1, 0, 0)")
        conn.execute("INSERT INTO message (ROWID, guid, is_from_me, date, item_type, associated_message_type, associated_message_guid) "
                     "VALUES (50, 'r-50', 1, 1, 0, 2000, 'p:0/late-target')")
        conn.execute("INSERT INTO message (ROWID, guid, is_from_me, date, item_type, associated_message_type, associated_message_guid) "
                     "VALUES (51, 'r-51', 0, 1, 0, 2001, 'bp:late-target')")
        conn.executemany("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, ?)", [(60,), (50,), (51,)])
        conn.commit()
        conn.close()
        page = get_chat_messages(db_path, "+15551234567", {}, limit=1)   # just message 60
        assert [m["rowid"] for m in page] == [60]
        assert len(page[0]["reactions"]) == 2

    def test_page_ignores_other_pages_reactions(self, tmp_path):
        from web_server import _get_reactions_for_messages
        db_path = TestReactions()._create_db_with_reactions(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        everything = _get_reactions_for_messages(conn, "+15551234567")
        later_page = _get_reactions_for_messages(conn, "+15551234567", since_rowid=10_000, guids=["no-such-guid"])
        conn.close()
        assert everything and later_page == {}

    def test_newest_page_first_and_paging(self, tmp_path):
        from web_server import get_chat_messages
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        newest = get_chat_messages(db_path, "+15551234567", {}, limit=2)
        older = get_chat_messages(db_path, "+15551234567", {}, limit=2, offset=2)
        assert [m["rowid"] for m in newest] == [2, 3]     # oldest-first within the page
        assert [m["rowid"] for m in older] == [1]
        assert get_chat_messages(db_path, "no-such-chat", {}) == []

    def test_unread_counts_respect_read_horizon(self, tmp_path):
        import web_server
        from web_server import get_recent_chats, _init_session_db, _set_read_horizon
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        _init_session_db(str(tmp_path / "state.db"))
        # Message 2 is incoming and unread (is_read defaults to 0); 1 and 3 are mine.
        conn = sqlite3.connect(db_path)
        conn.execute("INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, associated_message_type) "
                     "VALUES (4, 'guid-4', 'msg 4', 0, 1, 1, 0, 0)")
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 4)")
        conn.commit()
        conn.close()
        chat = [c for c in get_recent_chats(db_path, {}) if c["chat_identifier"] == "+15551234567"][0]
        assert chat["unread_count"] == 2
        _set_read_horizon("+15551234567", 2)     # opened in the web UI when 2 was the newest
        chat = [c for c in get_recent_chats(db_path, {}) if c["chat_identifier"] == "+15551234567"][0]
        assert chat["unread_count"] == 1
        # The preview is the last *message*, not a later tapback.
        conn = sqlite3.connect(db_path)
        conn.execute("INSERT INTO message (ROWID, guid, is_from_me, date, item_type, associated_message_type, associated_message_guid) "
                     "VALUES (90, 'r-90', 0, 9999999999999999999, 0, 2000, 'p:0/guid-3')")
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 90)")
        conn.commit()
        conn.close()
        chat = [c for c in get_recent_chats(db_path, {}) if c["chat_identifier"] == "+15551234567"][0]
        assert chat["last_text"] == "msg 4"


class TestGetChatMessagesEdgeCases:
    def test_message_with_attributedBody(self, tmp_path):
        """Line 396: attributedBody fallback when text is None."""
        from web_server import get_chat_messages
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(db_path)
        apple_ns = (1704067200 - APPLE_EPOCH_OFFSET) * 1_000_000_000
        # Insert message with no text but with attributedBody — use a dummy that won't parse
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, "
            "associated_message_type, attributedBody) VALUES (20, 'ab-1', NULL, 0, ?, 1, 0, 0, X'00')",
            (apple_ns + 20 * 1_000_000_000,)
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 20)")
        conn.commit()
        conn.close()
        # Should not crash — message may be skipped if attributedBody can't be parsed
        messages = get_chat_messages(db_path, "+15551234567", {})
        # Original 3 messages should still be there
        assert len(messages) >= 3

    def test_message_with_attachments(self, tmp_path):
        """Line 399-400: message with cache_has_attachments."""
        from web_server import get_chat_messages
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        photo = tmp_path / "photo.jpg"
        photo.write_bytes(b"\xff\xd8")
        conn = sqlite3.connect(db_path)
        apple_ns = (1704067200 - APPLE_EPOCH_OFFSET) * 1_000_000_000
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, "
            "cache_has_attachments, item_type, associated_message_type) "
            "VALUES (21, 'att-1', 'see pic', 0, ?, 1, 1, 0, 0)",
            (apple_ns + 21 * 1_000_000_000,)
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 21)")
        conn.execute(
            "INSERT INTO attachment (ROWID, filename, mime_type, transfer_name, total_bytes) "
            "VALUES (1, ?, 'image/jpeg', 'photo.jpg', 1024)", (str(photo),)
        )
        conn.execute("INSERT INTO message_attachment_join (message_id, attachment_id) VALUES (21, 1)")
        conn.commit()
        conn.close()
        messages = get_chat_messages(db_path, "+15551234567", {})
        att_msg = [m for m in messages if m["text"] == "see pic"][0]
        assert len(att_msg["attachments"]) == 1

    def test_message_with_zero_date(self, tmp_path):
        """Line 405-406: message with date = 0."""
        from web_server import get_chat_messages
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, associated_message_type) "
            "VALUES (22, 'zero-date', 'no date', 0, 0, 1, 0, 0)"
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 22)")
        conn.commit()
        conn.close()
        messages = get_chat_messages(db_path, "+15551234567", {})
        zero_msg = [m for m in messages if m["text"] == "no date"][0]
        assert zero_msg["timestamp"] == ""

    def test_message_with_delivery_status(self, tmp_path):
        """Lines 416-421: status for sent messages."""
        from web_server import get_chat_messages
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(db_path)
        apple_ns = (1704067200 - APPLE_EPOCH_OFFSET) * 1_000_000_000
        # Sent, delivered
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, "
            "associated_message_type, date_delivered, date_read) "
            "VALUES (23, 'del-1', 'delivered msg', 1, ?, 1, 0, 0, ?, 0)",
            (apple_ns + 23 * 1_000_000_000, apple_ns + 24 * 1_000_000_000)
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 23)")
        # Sent, read
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, "
            "associated_message_type, date_delivered, date_read) "
            "VALUES (24, 'read-1', 'read msg', 1, ?, 1, 0, 0, ?, ?)",
            (apple_ns + 25 * 1_000_000_000, apple_ns + 26 * 1_000_000_000, apple_ns + 27 * 1_000_000_000)
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 24)")
        conn.commit()
        conn.close()
        messages = get_chat_messages(db_path, "+15551234567", {})
        del_msg = [m for m in messages if m["text"] == "delivered msg"][0]
        assert del_msg["status"] == "delivered"
        read_msg = [m for m in messages if m["text"] == "read msg"][0]
        assert read_msg["status"] == "read"

    def test_null_text_null_body_skipped(self, tmp_path):
        """Line 407-408: messages with no text, no body, no attachments are skipped."""
        from web_server import get_chat_messages
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(db_path)
        apple_ns = (1704067200 - APPLE_EPOCH_OFFSET) * 1_000_000_000
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, "
            "associated_message_type, attributedBody) "
            "VALUES (25, 'empty-1', NULL, 0, ?, 1, 0, 0, NULL)",
            (apple_ns + 30 * 1_000_000_000,)
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 25)")
        conn.commit()
        conn.close()
        messages = get_chat_messages(db_path, "+15551234567", {})
        # The empty message should be skipped
        guids = [m.get("guid") for m in messages]
        assert "empty-1" not in str(messages)

    def test_reply_to_from_me(self, tmp_path):
        """Line 429,432: reply_to with reply_to_from_me and resolve sender."""
        from web_server import get_chat_messages
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        conn = sqlite3.connect(db_path)
        apple_ns = (1704067200 - APPLE_EPOCH_OFFSET) * 1_000_000_000
        # Original message from me (handle_id=0 since it's from me)
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, associated_message_type) "
            "VALUES (30, 'orig-me', 'my original', 1, ?, 0, 0, 0)",
            (apple_ns + 30 * 1_000_000_000,)
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 30)")
        # Reply to it from someone else
        conn.execute(
            "INSERT INTO message (ROWID, guid, text, is_from_me, date, handle_id, item_type, "
            "associated_message_type, thread_originator_guid) "
            "VALUES (31, 'reply-me', 'replying to you', 0, ?, 1, 0, 0, 'orig-me')",
            (apple_ns + 31 * 1_000_000_000,)
        )
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (1, 31)")
        conn.commit()
        conn.close()
        messages = get_chat_messages(db_path, "+15551234567", {})
        reply = [m for m in messages if m["text"] == "replying to you"][0]
        assert reply["reply_to"] is not None
        assert reply["reply_to"]["is_from_me"] is True
        assert reply["reply_to"]["sender"] == "me"


class TestCustomEmojiFromBody:
    def test_extract_from_attributed_body(self):
        """Lines 269-271: fallback to attributedBody for emoji extraction."""
        from web_server import _extract_custom_emoji
        # When text is None but attributed_body has content, it should try to parse
        # We pass a dummy body that won't parse — should return None gracefully
        assert _extract_custom_emoji(None, b"\x00\x01\x02") is None


class TestAttachmentEndpointEdgeCases:
    def _make_client(self, tmp_path):
        from web_server import create_app
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        config = Config(
            imessage=IMessageConfig(db_path=db_path),
            app=AppConfig(state_db=str(tmp_path / "state.db"), temp_dir=str(tmp_path / "tmp")),
            web=WebConfig(password="testpass"),
        )
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        app = create_app(core)
        from fastapi.testclient import TestClient
        return TestClient(app), core

    def _login(self, client):
        client.post("/login", data={"password": "testpass"})

    def test_serve_valid_attachment(self, tmp_path):
        """Lines 635-655: successful attachment serving."""
        from web_server import _attachment_registry
        client, _ = self._make_client(tmp_path)
        self._login(client)
        f = tmp_path / "test.txt"
        f.write_text("hello")
        token = "test-token-123"
        _attachment_registry[token] = (str(f), time.time())
        resp = client.get(f"/api/attachments/{token}/test.txt")
        assert resp.status_code == 200
        assert resp.text == "hello"
        del _attachment_registry[token]

    def test_serve_expired_attachment(self, tmp_path):
        """Line 636-638: expired attachment returns 404."""
        from web_server import _attachment_registry
        client, _ = self._make_client(tmp_path)
        self._login(client)
        f = tmp_path / "old.txt"
        f.write_text("old data")
        token = "expired-tok"
        _attachment_registry[token] = (str(f), time.time() - 7200)
        resp = client.get(f"/api/attachments/{token}/old.txt")
        assert resp.status_code == 404

    def test_serve_missing_file_attachment(self, tmp_path):
        """Line 639-640: file doesn't exist on disk."""
        from web_server import _attachment_registry
        client, _ = self._make_client(tmp_path)
        self._login(client)
        token = "gone-tok"
        _attachment_registry[token] = ("/nonexistent/file.txt", time.time())
        resp = client.get(f"/api/attachments/{token}/file.txt")
        assert resp.status_code == 404
        del _attachment_registry[token]

    def test_serve_heic_attachment(self, tmp_path):
        """Lines 642-653: HEIC conversion path."""
        from web_server import _attachment_registry
        client, core = self._make_client(tmp_path)
        self._login(client)
        heic = tmp_path / "photo.heic"
        heic.write_bytes(b"\x00\x00\x00\x1cftyp")  # fake HEIC header
        token = "heic-tok"
        _attachment_registry[token] = (str(heic), time.time())
        # sips will fail on fake data, so it should fall back to serving the original
        resp = client.get(f"/api/attachments/{token}/photo.heic")
        assert resp.status_code == 200
        del _attachment_registry[token]


class TestWebSocketEndpoint:
    def _make_client(self, tmp_path):
        from web_server import create_app
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        config = Config(
            imessage=IMessageConfig(db_path=db_path),
            app=AppConfig(state_db=str(tmp_path / "state.db"), temp_dir=str(tmp_path / "tmp")),
            web=WebConfig(password="testpass"),
        )
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        app = create_app(core)
        from fastapi.testclient import TestClient
        return TestClient(app), core

    def _get_session(self, client):
        from web_server import _create_session
        return _create_session()

    def test_ws_auth_failure(self, tmp_path):
        """WebSocket rejected without valid session cookie."""
        from starlette.websockets import WebSocketDisconnect
        client, _ = self._make_client(tmp_path)
        client.cookies.set("session", "invalid")
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws") as ws:
                ws.receive_text()

    def test_ws_auth_success_and_send(self, tmp_path):
        """WebSocket connect via cookie auth and send a message."""
        client, core = self._make_client(tmp_path)
        token = self._get_session(client)
        client.cookies.set("session", token)
        core.sender = MagicMock()
        core.sender.send_text.return_value = True
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({
                "type": "send",
                "chat_identifier": "+15551234567",
                "chat_style": 45,
                "text": "hello from ws",
            }))
        core.sender.send_text.assert_called_once_with("+15551234567", 45, "hello from ws", service=None, chat_guids=[])

    def test_ws_send_failure_reported_to_client(self, tmp_path):
        """A send Messages rejects comes back as a failed send_result, not silence."""
        client, core = self._make_client(tmp_path)
        token = self._get_session(client)
        client.cookies.set("session", token)
        core.sender = MagicMock()
        core.sender.send_text.return_value = False
        core.sender.last_error = "Messages got an error"
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({
                "type": "send", "chat_identifier": "+15551234567", "chat_style": 45,
                "text": "hello", "client_id": "c123",
            }))
            while True:
                data = json.loads(ws.receive_text())
                if data.get("type") == "send_result":
                    break
        assert data == {"type": "send_result", "client_id": "c123", "chat_identifier": "+15551234567",
                        "ok": False, "error": "Messages got an error", "rowid": 0}

    def test_ws_signed_out_gets_a_readable_close_code(self, tmp_path):
        """No session → the socket is accepted then closed with 4401, so the
        page can tell "sign in again" from "network down" (a refused handshake
        reaches a browser as a bare 1006)."""
        from starlette.websockets import WebSocketDisconnect
        client, _ = self._make_client(tmp_path)
        client.cookies.set("session", "invalid")
        with client.websocket_connect("/ws") as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
        assert exc.value.code == 4401

    def test_ws_client_ping_answered(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        client.cookies.set("session", self._get_session(client))
        with client.websocket_connect("/ws") as ws:
            ws.send_text('{"type": "ping"}')
            assert json.loads(ws.receive_text()) == {"type": "pong"}

    def test_ws_send_refused_after_logout_everywhere(self, tmp_path):
        """A socket opened before "Log out everywhere" can't keep sending."""
        from starlette.websockets import WebSocketDisconnect
        from web_server import _logout_everywhere
        client, core = self._make_client(tmp_path)
        client.cookies.set("session", self._get_session(client))
        core.sender = MagicMock()
        with client.websocket_connect("/ws") as ws:
            _logout_everywhere()
            ws.send_text(json.dumps({"type": "send", "chat_identifier": "+15551234567",
                                     "chat_style": 45, "text": "should not go"}))
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
        assert exc.value.code == 4401
        core.sender.send_text.assert_not_called()

    def test_ws_send_confirmed_with_rowid_and_echoed_to_other_sessions(self, tmp_path):
        """A confirmed send reports its chat.db row to the sender, and shows up
        in every other open session (the poller skips the bridge's own sends)."""
        client, core = self._make_client(tmp_path)
        client.cookies.set("session", self._get_session(client))
        core.sender = MagicMock()
        core.sender.send_text.return_value = True
        core.find_sent_row = MagicMock(return_value=(42, 0, True))
        # Another signed-in browser. (A second TestClient socket would live on
        # its own event loop, which a real server never has.)
        other = AsyncMock()
        core._handlers[0].manager.active.append(other)
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({"type": "send", "chat_identifier": "+15551234567", "chat_style": 45,
                                     "text": "hi there", "client_id": "c9"}))
            assert json.loads(ws.receive_text()) == {
                "type": "send_result", "client_id": "c9", "chat_identifier": "+15551234567",
                "ok": True, "error": "", "rowid": 42}
            # The echo follows the verdict after a hop through a worker thread;
            # keep the socket busy until it has gone out.
            for _ in range(100):
                if other.send_text.called:
                    break
                ws.send_text('{"type": "ping"}')
                ws.receive_text()
                time.sleep(0.02)
        echo = json.loads(other.send_text.call_args[0][0])
        assert (echo["type"], echo["is_from_me"], echo["rowid"], echo["text"]) == ("message", True, 42, "hi there")

    def test_ws_attachment_only_send_gets_a_verdict(self, tmp_path):
        """A photo with no caption is confirmed too; with no verdict the page
        timed out and marked a delivered photo as failed."""
        client, core = self._make_client(tmp_path)
        client.cookies.set("session", self._get_session(client))
        tmp_dir = core.config.app.temp_dir
        os.makedirs(tmp_dir, exist_ok=True)
        path = os.path.join(os.path.abspath(tmp_dir), "pic.png")
        open(path, "wb").write(b"x")
        core.sender = MagicMock()
        core.sender.send_file.return_value = True
        core.find_sent_row = MagicMock(return_value=(7, 0, True))
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({"type": "send", "chat_identifier": "+15551234567", "chat_style": 45,
                                     "file_path": path, "client_id": "c1"}))
            data = json.loads(ws.receive_text())
        assert (data["type"], data["ok"], data["rowid"]) == ("send_result", True, 7)

    def test_ws_send_to_unknown_chat_is_refused_out_loud(self, tmp_path):
        """Not silently dropped: the page was left waiting 75s for a verdict."""
        client, core = self._make_client(tmp_path)
        client.cookies.set("session", self._get_session(client))
        core.sender = MagicMock()
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({"type": "send", "chat_identifier": "nope", "chat_style": 45,
                                     "text": "x", "client_id": "c1"}))
            data = json.loads(ws.receive_text())
        assert (data["type"], data["ok"], data["client_id"]) == ("send_result", False, "c1")
        core.sender.send_text.assert_not_called()

    def test_ws_send_to_chat_created_after_startup(self, tmp_path):
        """A thread that began after the bridge started (from the phone, say)
        can be replied to without restarting the bridge."""
        client, core = self._make_client(tmp_path)
        client.cookies.set("session", self._get_session(client))
        conn = sqlite3.connect(core.config.imessage.db_path)
        conn.execute("INSERT INTO chat (ROWID, chat_identifier, display_name, style) VALUES (9, '+15550009999', '', 45)")
        conn.commit()
        conn.close()
        core.sender = MagicMock()
        core.sender.send_text.return_value = True
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({"type": "send", "chat_identifier": "+15550009999", "chat_style": 45, "text": "hi"}))
            ws.send_text('{"type": "ping"}')
            ws.receive_text()
        core.sender.send_text.assert_called_once()

    def test_ws_group_unknown_to_messages_restarts_group(self, tmp_path):
        """Sending in a group Messages no longer has (-1728) starts a new group
        with the same people and points the page at it."""
        client, core = self._make_client(tmp_path)
        token = self._get_session(client)
        client.cookies.set("session", token)
        core.sender = MagicMock()
        core.sender.send_text.return_value = False
        core.sender.last_error = 'Can’t get chat id "RCS;+;chat123". (-1728)'
        core.sender.create_group_and_send.return_value = (True, "chatNEW", "")
        real_find = core.find_sent_row
        core.find_sent_row = lambda cid, before, **kw: (10, 0, True) if cid == "chatNEW" else real_find(cid, before, **kw)
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({"type": "send", "chat_identifier": "chat123", "chat_style": 43,
                                     "text": "hi both", "client_id": "c9"}))
            while True:
                data = json.loads(ws.receive_text())
                if data.get("type") == "send_result":
                    break
        assert data["ok"] is True and data["client_id"] == "c9"
        assert data["moved_to"]["chat_identifier"] == "chatNEW"
        args, kwargs = core.sender.create_group_and_send.call_args
        assert sorted(args[0]) == ["+15551234567", "+15559876543"] and args[1] == "hi both"
        assert kwargs["exclude"] == "chat123"

    def test_ws_group_found_under_other_id_follows_it(self, tmp_path):
        """Messages had the people under another group id: the send is
        confirmed in that chat and the page is moved there."""
        client, core = self._make_client(tmp_path)
        token = self._get_session(client)
        client.cookies.set("session", token)
        core.sender = MagicMock()
        core.sender.send_text.return_value = True
        core.sender.sent_to = "chatOTHER"
        checked = []
        def find(cid, before, **kw):
            checked.append(cid)
            return (11, 0, True) if cid == "chatOTHER" else None
        core.find_sent_row = find
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({"type": "send", "chat_identifier": "chat123", "chat_style": 43,
                                     "text": "hi both", "client_id": "c11"}))
            while True:
                data = json.loads(ws.receive_text())
                if data.get("type") == "send_result":
                    break
        assert data["ok"] is True and data["rowid"] == 11
        assert data["moved_to"]["chat_identifier"] == "chatOTHER"
        assert set(checked) == {"chatOTHER"}
        core.sender.create_group_and_send.assert_not_called()
        _, kwargs = core.sender.send_text.call_args
        assert sorted(kwargs["members"]) == ["+15551234567", "+15559876543"]

    def test_ws_restarted_group_send_that_fails_is_reported(self, tmp_path):
        """The new group appearing isn't enough: if its message errors, say so."""
        client, core = self._make_client(tmp_path)
        token = self._get_session(client)
        client.cookies.set("session", token)
        core.sender = MagicMock()
        core.sender.send_text.return_value = False
        core.sender.last_error = 'Can’t get chat id "RCS;+;chat123". (-1728)'
        core.sender.create_group_and_send.return_value = (True, "chatNEW", "")
        core.find_sent_row = lambda cid, before, **kw: (10, 22, False) if cid == "chatNEW" else None
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({"type": "send", "chat_identifier": "chat123", "chat_style": 43,
                                     "text": "hi both", "client_id": "c10"}))
            while True:
                data = json.loads(ws.receive_text())
                if data.get("type") == "send_result":
                    break
        assert data["ok"] is False and "moved_to" not in data
        assert "chatNEW" in data["error"] and "error 22" in data["error"]

    def test_ws_unknown_chat_ignored(self, tmp_path):
        """Message to unknown chat is ignored."""
        client, core = self._make_client(tmp_path)
        token = self._get_session(client)
        client.cookies.set("session", token)
        core.sender = MagicMock()
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({
                "type": "send",
                "chat_identifier": "unknown-chat-id",
                "chat_style": 45,
                "text": "should be ignored",
            }))
        core.sender.send_text.assert_not_called()

    def test_ws_oversized_data_ignored(self, tmp_path):
        """Oversized raw data is skipped."""
        client, core = self._make_client(tmp_path)
        token = self._get_session(client)
        client.cookies.set("session", token)
        core.sender = MagicMock()
        huge = "x" * 25000
        with client.websocket_connect("/ws") as ws:
            ws.send_text(huge)
        core.sender.send_text.assert_not_called()

    def test_ws_empty_text_not_sent(self, tmp_path):
        """Empty text doesn't trigger send."""
        client, core = self._make_client(tmp_path)
        token = self._get_session(client)
        client.cookies.set("session", token)
        core.sender = MagicMock()
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({
                "type": "send",
                "chat_identifier": "+15551234567",
                "chat_style": 45,
                "text": "",
            }))
        core.sender.send_text.assert_not_called()


class TestLoginRateLimit:
    def _make_client(self, tmp_path):
        from web_server import create_app, _login_attempts
        _login_attempts.clear()
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        config = Config(
            imessage=IMessageConfig(db_path=db_path),
            app=AppConfig(state_db=str(tmp_path / "state.db"), temp_dir=str(tmp_path / "tmp")),
            web=WebConfig(password="testpass"),
        )
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        app = create_app(core)
        from fastapi.testclient import TestClient
        return TestClient(app)

    def test_rate_limit_after_5_failures(self, tmp_path):
        client = self._make_client(tmp_path)
        for _ in range(5):
            resp = client.post("/login", data={"password": "wrong"})
            assert resp.status_code == 401
        # 6th attempt should be rate limited
        resp = client.post("/login", data={"password": "wrong"})
        assert resp.status_code == 429
        assert "Too many attempts" in resp.text

    def test_successful_login_resets_attempts(self, tmp_path):
        client = self._make_client(tmp_path)
        for _ in range(3):
            client.post("/login", data={"password": "wrong"})
        # Successful login should clear attempts
        resp = client.post("/login", data={"password": "testpass"}, follow_redirects=False)
        assert resp.status_code == 303


class TestNoPasswordMode:
    def test_login_redirects_when_no_password(self, tmp_path):
        from web_server import create_app
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        config = Config(
            imessage=IMessageConfig(db_path=db_path),
            app=AppConfig(state_db=str(tmp_path / "state.db"), temp_dir=str(tmp_path / "tmp")),
            web=WebConfig(password=""),
        )
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        app = create_app(core)
        from fastapi.testclient import TestClient
        client = TestClient(app)
        resp = client.get("/login", follow_redirects=False)
        assert resp.status_code == 303

    def test_api_accessible_without_password(self, tmp_path):
        from web_server import create_app
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        config = Config(
            imessage=IMessageConfig(db_path=db_path),
            app=AppConfig(state_db=str(tmp_path / "state.db"), temp_dir=str(tmp_path / "tmp")),
            web=WebConfig(password=""),
        )
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        app = create_app(core)
        from fastapi.testclient import TestClient
        client = TestClient(app)
        resp = client.get("/api/chats")
        assert resp.status_code == 200


def test_history_marks_errored_message_failed(tmp_path):
    from web_server import get_chat_messages
    db = _create_test_chatdb(str(tmp_path / "chat.db"))
    conn = sqlite3.connect(db)
    conn.execute("UPDATE message SET error = 22 WHERE ROWID = 3")  # ROWID 3 is from me
    conn.commit()
    conn.close()
    msgs = get_chat_messages(db, "+15551234567", {})
    by_id = {m["rowid"]: m for m in msgs}
    assert by_id[3]["status"] == "failed"
    assert by_id[1]["status"] == "sent"


# --- Hardening: what a hostile message, a hostile page or a copied file can do ---

class TestHardening:
    _make_client = TestAppEndpoints._make_client
    _login = TestAppEndpoints._login

    def test_session_cookie_is_not_what_the_database_stores(self, tmp_path):
        import web_server
        client, _ = self._make_client(tmp_path)
        cookie = self._login(client)
        stored = [r[0] for r in web_server._session_db.execute("SELECT token FROM sessions")]
        assert stored == [web_server._token_key(cookie)] and cookie not in stored
        assert client.get("/api/session").status_code == 200
        client.get("/logout")
        assert web_server._session_db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0

    def test_sessions_from_before_hashing_survive_the_upgrade(self, tmp_path):
        import web_server
        path = str(tmp_path / "old.db")
        web_server._init_session_db(path)
        web_server._session_db.execute(
            "INSERT INTO sessions (token, expiry, last_seen) VALUES (?, ?, ?)",
            ("old-raw-cookie-value", time.time() + 3600, time.time()))
        web_server._session_db.commit()
        web_server._session_db.close()
        web_server._init_session_db(path)       # restart on the new code
        assert web_server._valid_session("old-raw-cookie-value")
        assert b"old-raw-cookie-value" not in open(path, "rb").read()
        assert oct(os.stat(path).st_mode & 0o777) == "0o600"

    def test_pages_carry_a_policy_that_only_runs_our_scripts(self, tmp_path):
        import re
        client, _ = self._make_client(tmp_path)
        login = client.get("/login")
        self._login(client)
        for resp in (login, client.get("/")):
            csp = resp.headers["content-security-policy"]
            nonce = re.search(r"script-src 'self' 'nonce-([^']+)'", csp).group(1)
            assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp
            assert "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
            # Every inline script carries this response's nonce; none has an inline handler.
            inline = re.findall(r"<script(?![^>]*\bsrc=)([^>]*)>", resp.text)
            assert inline and all(f'nonce="{nonce}"' in attrs for attrs in inline)
            assert not re.search(r"<[^>]+\son[a-z]+=\"", resp.text)
            assert resp.headers["x-content-type-options"] == "nosniff"
            assert resp.headers["x-frame-options"] == "DENY"
            assert resp.headers["referrer-policy"] == "same-origin"
            assert resp.headers["cache-control"] == "no-store"
        assert client.get("/login").headers["content-security-policy"] != login.headers["content-security-policy"]

    def test_hsts_only_over_https(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        assert "strict-transport-security" not in client.get("/api/version").headers
        from fastapi.testclient import TestClient
        secure = TestClient(client.app, base_url="https://testserver")
        assert "max-age=" in secure.get("/api/version").headers["strict-transport-security"]

    def test_posts_from_another_origin_are_refused(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        self._login(client)
        body = {"max_rowid": 5}
        url = "/api/chats/+15551234567/read"
        assert client.post(url, json=body).status_code == 200                                   # no Origin: not a browser
        assert client.post(url, json=body, headers={"Origin": "http://testserver"}).status_code == 200
        # A sibling subdomain is "same site" to the cookie, so it must be stopped here.
        assert client.post(url, json=body, headers={"Origin": "http://evil.testserver"}).status_code == 403
        assert client.post(url, json=body, headers={"Origin": "null"}).status_code == 403
        assert client.post(url, json=body, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
        assert client.post(url, json=body, headers={"Sec-Fetch-Site": "cross-site", "Origin": "http://testserver"}).status_code == 403
        # A browser may blank Origin on a same-origin form post; its Sec-Fetch-Site still vouches for it.
        assert client.post(url, json=body, headers={"Sec-Fetch-Site": "same-origin", "Origin": "null"}).status_code == 200
        assert client.post("/logout-all", headers={"Origin": "https://example.com"}, follow_redirects=False).status_code == 403
        assert client.get("/api/session").status_code == 200       # still signed in

    def test_configured_origins_are_allowed(self, tmp_path):
        from web_server import create_app
        db_path = _create_test_chatdb(str(tmp_path / "chat.db"))
        config = Config(
            imessage=IMessageConfig(db_path=db_path),
            app=AppConfig(state_db=str(tmp_path / "state.db"), temp_dir=str(tmp_path / "tmp")),
            web=WebConfig(password="", allowed_origins=["https://other.example"]),
        )
        with patch("app_core.IMessageReader"):
            core = AppCore(config)
        from fastapi.testclient import TestClient
        client = TestClient(create_app(core))
        url = "/api/chats/+15551234567/read"
        assert client.post(url, json={"max_rowid": 1}, headers={"Origin": "https://other.example"}).status_code == 200
        assert client.post(url, json={"max_rowid": 1}, headers={"Origin": "https://nope.example"}).status_code == 403

    def test_websocket_from_another_origin_is_refused(self, tmp_path):
        from starlette.websockets import WebSocketDisconnect
        client, _ = self._make_client(tmp_path)
        self._login(client)
        with client.websocket_connect("/ws", headers={"Origin": "http://testserver"}) as ws:
            ws.send_text(json.dumps({"type": "ping"}))
            assert json.loads(ws.receive_text())["type"] == "pong"
        with pytest.raises(WebSocketDisconnect) as e:
            with client.websocket_connect("/ws", headers={"Origin": "http://evil.testserver"}) as ws:
                ws.receive_text()
        assert e.value.code == 1008

    def test_attachments_that_could_run_as_pages_are_downloads(self, tmp_path):
        from web_server import _attachment_registry
        client, _ = self._make_client(tmp_path)
        self._login(client)
        files = {"evil.html": b"<script>alert(1)</script>", "drawing.svg": b"<svg xmlns='http://www.w3.org/2000/svg'/>",
                 "photo.png": b"\x89PNG\r\n", "clip.mp4": b"\x00\x00\x00\x18ftyp", "notes.pdf": b"%PDF-1.4"}
        got = {}
        for name, data in files.items():
            (tmp_path / name).write_bytes(data)
            _attachment_registry["tok-" + name] = (str(tmp_path / name), time.time())
            got[name] = client.get(f"/api/attachments/tok-{name}/{name}")
            del _attachment_registry["tok-" + name]
        for name in ("evil.html", "drawing.svg"):
            h = got[name].headers
            assert h["content-disposition"].startswith("attachment"), name
            assert h["content-security-policy"].startswith("sandbox"), name
            assert h["x-content-type-options"] == "nosniff"
        for name in ("photo.png", "clip.mp4", "notes.pdf"):
            h = got[name].headers
            assert "content-disposition" not in h and "content-security-policy" not in h, name
            assert h["x-content-type-options"] == "nosniff"
            assert h["cache-control"] == "private, max-age=3600"

    def test_a_photo_is_converted_once_however_often_it_is_viewed(self, tmp_path):
        from web_server import _attachment_registry
        client, core = self._make_client(tmp_path)
        self._login(client)
        heic = tmp_path / "photo.heic"
        heic.write_bytes(b"not really a photo")
        calls = []

        def fake_sips(cmd, **kwargs):
            calls.append(cmd)
            with open(cmd[cmd.index("--out") + 1], "wb") as f:
                f.write(b"\xff\xd8jpeg")

        with patch("subprocess.run", side_effect=fake_sips):
            for token in ("first-view", "second-view", "third-view"):   # each page load mints a new link
                _attachment_registry[token] = (str(heic), time.time())
                resp = client.get(f"/api/attachments/{token}/photo.heic")
                assert resp.status_code == 200 and resp.headers["content-type"] == "image/jpeg"
                del _attachment_registry[token]
        assert len(calls) == 1
        made = os.listdir(core.config.app.temp_dir)
        assert len(made) == 1 and made[0].startswith("heic-") and made[0].endswith(".jpg")

    def test_stale_temp_files_are_removed_and_fresh_ones_kept(self, tmp_path):
        from web_server import _prune_dir
        old, new, sub = tmp_path / "old.jpg", tmp_path / "new.jpg", tmp_path / "keep-dir"
        old.write_bytes(b"x"); new.write_bytes(b"x"); sub.mkdir()
        week_ago = time.time() - 7 * 86400
        os.utime(old, (week_ago, week_ago)); os.utime(sub, (week_ago, week_ago))
        assert _prune_dir(str(tmp_path), 3 * 86400) == 1
        assert not old.exists() and new.exists() and sub.exists()
        assert _prune_dir(str(tmp_path / "missing"), 60) == 0

    def test_wrong_passwords_from_many_addresses_pause_password_login(self, tmp_path):
        import web_server
        client, _ = self._make_client(tmp_path)
        cap = WebConfig().login_rate_limit * 6
        for i in range(cap):
            web_server._login_attempts.clear()      # as if every guess came from a new address
            assert client.post("/login", data={"password": f"guess{i}"}).status_code == 401
        web_server._login_attempts.clear()
        resp = client.post("/login", data={"password": "testpass"}, follow_redirects=False)
        assert resp.status_code == 429 and "paused" in resp.text
        assert client.cookies.get("session") is None

    def test_upload_extension_cannot_carry_anything_odd(self, tmp_path):
        client, core = self._make_client(tmp_path)
        self._login(client)
        resp = client.post("/api/upload", files={"file": ("x.p n\"g;rm", b"data", "image/png")})
        assert resp.status_code == 200
        assert os.path.basename(resp.json()["file_path"]).endswith(".png")
        resp = client.post("/api/upload", files={"file": ("pic.JPEG", b"data", "image/jpeg")})
        assert resp.json()["file_path"].endswith(".jpeg")


def test_identifiers_must_match_to_the_last_character():
    from imessage_sender import _validate_identifier
    assert _validate_identifier("+15551234567", 45)
    assert not _validate_identifier("+15551234567\n", 45)
    assert not _validate_identifier("chat0123abcd\n", 43)
