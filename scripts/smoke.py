"""End-to-end check of the bridge in a real browser, against the staging copy.

    venv-brew/bin/python scripts/smoke.py [--headed] [--only NAME]

Starts scripts/staging.py's app on a spare port with fresh demo data, drives
the page in Chrome, and exits non-zero if any check fails. Run it before
every deploy (scripts/deploy.sh does). Nothing here touches the live bridge,
the real chat.db, or Messages.
"""
import argparse
import os
import socket
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import staging  # noqa: E402

A, B, C, GROUP = "+15550000001", "+15550000002", "+15550000003", "chat1000000000000001"
CHECKS = []


def check(fn):
    CHECKS.append(fn)
    return fn


def known_issue(why: str):
    """A check for something not fixed yet: reported, but doesn't fail the run.
    If it starts passing, the run says so (then make it a plain @check)."""
    def mark(fn):
        fn.known_issue = why
        CHECKS.append(fn)
        return fn
    return mark


class Ctx:
    def __init__(self, page, demo, core, base):
        self.page, self.demo, self.core, self.base = page, demo, core, base
        self.problems: list[str] = []          # page errors seen so far

    def open(self, chat: str):
        self.page.click(f'.chat-item[data-chat-id="{chat}"]')
        self.page.wait_for_function("id => state.chatId === id && document.querySelectorAll('#messages .msg').length > 0",
                                    arg=chat, timeout=8000)

    def wait_row(self, rowid: int, timeout: int = 8000):
        self.page.wait_for_selector(f'#messages .msg[data-rowid="{rowid}"]', timeout=timeout)

    def rowids(self) -> list[int]:
        return self.page.eval_on_selector_all("#messages .msg[data-rowid]", "els => els.map(e => Number(e.dataset.rowid))")

    def send(self, text: str):
        self.page.fill("#msg-input", text)
        self.page.click("#send-btn")

    def bubble(self, text: str):
        return self.page.locator("#messages .msg.from-me", has_text=text).last


@check
def signs_in_and_lists_chats(t: Ctx):
    assert t.page.locator(".chat-item").count() == 4


@check
def opens_a_conversation(t: Ctx):
    t.open(A)
    ids = t.rowids()
    assert len(ids) == 100 and ids == sorted(ids), "latest 100 messages, in order"


@check
def incoming_message_appears_live(t: Ctx):
    t.open(A)
    rid = t.demo.add_message(A, "live hello")
    t.wait_row(rid)
    assert t.rowids()[-1] == rid


@check
def message_in_another_chat_marks_it_unread(t: Ctx):
    t.open(A)
    t.demo.add_message(B, "for the other thread")
    t.page.wait_for_function(
        "id => { const b = document.querySelector(`.chat-item[data-chat-id=\"${id}\"] .unread-badge`); "
        "return b && b.textContent.trim() !== '' && b.offsetParent !== null; }", arg=B, timeout=8000)


@check
def tapback_shows_after_reopening(t: Ctx):
    t.open(A)
    rid = t.demo.add_message(A, "react to me")
    t.wait_row(rid)
    t.demo.add_message(A, None, reaction_to=rid)
    t.open(C)
    t.open(A)
    t.page.wait_for_selector(f'#messages .msg[data-rowid="{rid}"] .reaction', timeout=8000)


@check
def sending_shows_a_confirmed_bubble(t: Ctx):
    t.open(C)
    before = t.demo.count("is_from_me = 1")
    t.send("smoke send one")
    b = t.bubble("smoke send one")
    b.wait_for(timeout=5000)
    t.page.wait_for_function(
        "() => [...document.querySelectorAll('#messages .msg.from-me')].some(b => b.textContent.includes('smoke send one') && b.dataset.rowid)",
        timeout=15000)
    assert "send-failed" not in (b.get_attribute("class") or "")
    assert t.demo.count("is_from_me = 1") == before + 1, "exactly one row written"


@check
def refused_send_is_marked_failed_with_the_reason(t: Ctx):
    t.open(C)
    before = t.demo.count("is_from_me = 1")
    t.send("smoke [fail] two")
    b = t.bubble("smoke [fail] two")
    t.page.wait_for_function(
        "() => [...document.querySelectorAll('#messages .msg.send-failed')].some(b => b.textContent.includes('smoke [fail] two'))",
        timeout=15000)
    assert "demo refusal" in b.inner_text()
    assert t.demo.count("is_from_me = 1") == before


@check
def message_messages_marks_not_delivered_turns_failed(t: Ctx):
    t.open(C)
    t.send("smoke [error] three")
    t.page.wait_for_function(
        "() => [...document.querySelectorAll('#messages .msg.send-failed')].some(b => b.textContent.includes('smoke [error] three'))",
        timeout=20000)


@check
def switching_quickly_never_sticks_on_loading(t: Ctx):
    chats = [A, B, C, GROUP]
    for i in range(24):
        t.page.click(f'.chat-item[data-chat-id="{chats[i % 4]}"]')
        t.page.wait_for_timeout(60 if i % 3 else 250)
    t.page.wait_for_function(
        "() => document.querySelectorAll('#messages .msg').length > 0 && !document.querySelector('#messages .msgs-note')",
        timeout=10000)
    for c in chats:
        t.open(c)


@check
def group_conversation_opens(t: Ctx):
    t.open(GROUP)
    assert len(t.rowids()) == 100


@check
def older_messages_load_on_scrolling_up(t: Ctx):
    t.open(B)
    t.page.eval_on_selector("#messages", "el => { el.scrollTop = 0; el.dispatchEvent(new Event('scroll')); }")
    t.page.wait_for_function("() => document.querySelectorAll('#messages .msg[data-rowid]').length > 100", timeout=8000)
    ids = t.rowids()
    assert ids == sorted(ids) and len(set(ids)) == len(ids), "older page is prepended in order, no duplicates"


@check
def message_the_live_feed_missed_appears_in_its_place(t: Ctx):
    t.open(A)
    ids = t.rowids()
    missed = ids[-3] + 5                       # between two messages already on screen: never sent live
    t.demo.add_message(A, "the one that was skipped", rowid=missed)
    t.wait_row(missed)
    now = t.rowids()
    assert now == sorted(now) and now.index(missed) == len(now) - 3, "inserted where it belongs, not at the end"


@check
def tapback_appears_without_reopening(t: Ctx):
    t.open(A)
    target = t.rowids()[-2]
    t.demo.add_message(A, None, reaction_to=target)
    t.page.wait_for_selector(f'#messages .msg[data-rowid="{target}"] .reaction', timeout=8000)


@check
def unsent_message_disappears(t: Ctx):
    t.open(A)
    rid = t.demo.add_message(A, "about to be unsent")
    t.wait_row(rid)
    t.demo.delete_message(rid)
    t.page.wait_for_selector(f'#messages .msg[data-rowid="{rid}"]', state="detached", timeout=8000)
    ids = t.rowids()
    assert ids == sorted(ids) and len(ids) >= 100


@check
def edited_message_updates(t: Ctx):
    t.open(A)
    rid = t.demo.add_message(A, "before the edit")
    t.wait_row(rid)
    t.demo.run("UPDATE message SET text = 'after the edit', date_edited = date + 1 WHERE ROWID = ?", (rid,))
    t.page.wait_for_function("id => (document.querySelector(`#messages .msg[data-rowid=\"${id}\"]`) || {textContent: ''})"
                             ".textContent.includes('after the edit')", arg=rid, timeout=8000)


@check
def delivery_receipt_lands_on_its_own_message(t: Ctx):
    t.open(C)
    t.send("receipt one")
    t.send("receipt two")
    t.page.wait_for_function("() => [...document.querySelectorAll('#messages .msg.from-me[data-rowid]')]"
                             ".filter(b => b.textContent.includes('receipt ')).length === 2", timeout=15000)
    first = t.page.evaluate("() => Number([...document.querySelectorAll('#messages .msg.from-me[data-rowid]')]"
                            ".find(b => b.textContent.includes('receipt one')).dataset.rowid)")
    t.demo.run("UPDATE message SET date_delivered = date + 1, is_delivered = 1 WHERE ROWID = ?", (first,))
    t.page.wait_for_function("id => document.querySelector(`#messages .msg[data-rowid=\"${id}\"]`).dataset.status === 'delivered'",
                             arg=first, timeout=8000)
    status_two = t.page.evaluate("() => [...document.querySelectorAll('#messages .msg.from-me[data-rowid]')]"
                                 ".find(b => b.textContent.includes('receipt two')).dataset.status")
    assert status_two == "sent", f"the newer message keeps its own status, got {status_two!r}"


@check
def catching_up_keeps_your_place_when_scrolled_up(t: Ctx):
    t.open(B)
    t.page.eval_on_selector("#messages", "el => { el.scrollTop = Math.floor(el.scrollHeight / 2); }")
    t.page.wait_for_timeout(300)
    seen = t.page.evaluate("""() => { const el = document.getElementById('messages'); const top = el.getBoundingClientRect().top;
        const b = [...el.querySelectorAll('.msg[data-rowid]')].find(b => b.getBoundingClientRect().top >= top);
        return {rowid: b.dataset.rowid, y: Math.round(b.getBoundingClientRect().top)}; }""")
    ids = t.rowids()
    missed = ids[-4] + 5
    t.demo.add_message(B, "skipped while reading back", rowid=missed)
    t.wait_row(missed)
    y = t.page.evaluate("id => Math.round(document.querySelector(`#messages .msg[data-rowid=\"${id}\"]`).getBoundingClientRect().top)",
                        seen["rowid"])
    assert abs(y - seen["y"]) <= 4, f"the message being read moved by {y - seen['y']}px"


def _sent_bubble(t: Ctx, text: str, timeout: int = 20000) -> dict:
    """Wait for my bubble with `text` to be confirmed or failed; its state."""
    t.page.wait_for_function(
        "txt => [...document.querySelectorAll('#messages .msg.from-me')].some(b => b.textContent.includes(txt) && "
        "(b.dataset.rowid || b.classList.contains('send-failed')))", arg=text, timeout=timeout)
    return t.page.evaluate(
        "txt => { const b = [...document.querySelectorAll('#messages .msg.from-me')].filter(b => b.textContent.includes(txt)); "
        "return {count: b.length, rowids: b.map(x => Number(x.dataset.rowid || 0)), failed: b.some(x => x.classList.contains('send-failed')), "
        "text: b.map(x => x.innerText).join(' | ')}; }", text)


@check
def send_messages_was_slow_to_answer_ends_as_sent(t: Ctx):
    t.open(C)
    before = t.demo.count("is_from_me = 1")
    t.send("smoke [slow] four")
    b = _sent_bubble(t, "smoke [slow] four")
    assert not b["failed"] and b["rowids"][0], f"should be confirmed, not failed: {b}"
    assert t.demo.count("is_from_me = 1") == before + 1


@check
def send_that_never_happened_is_failed_with_advice(t: Ctx):
    t.open(C)
    before = t.demo.count("is_from_me = 1")
    t.send("smoke [lost] five")
    b = _sent_bubble(t, "smoke [lost] five", timeout=30000)
    assert b["failed"] and "didn't answer" in b["text"], b
    assert t.demo.count("is_from_me = 1") == before


@check
def another_message_of_mine_is_not_mistaken_for_the_send(t: Ctx):
    t.open(C)
    t.send("smoke [rival] six")
    b = _sent_bubble(t, "smoke [rival] six")
    assert not b["failed"]
    mine = t.demo.count("ROWID = ? AND text = ?", (b["rowids"][0], "smoke [rival] six"))
    assert mine == 1, "the bubble was matched to the phone's message instead of its own"
    t.page.wait_for_function("() => [...document.querySelectorAll('#messages .msg.from-me[data-rowid]')]"
                             ".some(b => b.textContent.includes('typed on my phone just then'))", timeout=8000)


@check
def two_identical_sends_each_get_their_own_row(t: Ctx):
    t.open(C)
    t.send("same thing twice")
    t.send("same thing twice")
    t.page.wait_for_function("() => [...document.querySelectorAll('#messages .msg.from-me[data-rowid]')]"
                             ".filter(b => b.textContent.includes('same thing twice')).length === 2", timeout=20000)
    b = _sent_bubble(t, "same thing twice")
    assert len(set(b["rowids"])) == 2 and not b["failed"], b


@check
def banner_when_messages_stops_answering(t: Ctx):
    t.open(A)
    t.core.sender.messages_down = "demo outage"
    try:
        t.page.wait_for_selector("#health-banner.show", timeout=15000)
        assert "isn't answering" in t.page.inner_text("#health-banner")
    finally:
        t.core.sender.messages_down = ""
    t.page.wait_for_selector("#health-banner.show", state="detached", timeout=15000)


_PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                     "0000000d49444154789c6360f8cfc0f01f0005000201a5a2b1d10000000049454e44ae426082")


@check
def picture_shows_and_its_link_survives_a_restart(t: Ctx):
    import web_server
    os.makedirs(os.path.join(staging.STAGING, "attachments"), exist_ok=True)
    path = os.path.join(staging.STAGING, "attachments", "pixel.png")
    with open(path, "wb") as f:
        f.write(_PNG)
    t.open(A)
    rid = t.demo.add_message(A, None, link=False)
    t.demo.add_attachment(rid, path)
    t.demo.link(rid, A)
    t.wait_row(rid)
    img = f'#messages .msg[data-rowid="{rid}"] img.msg-img'
    t.page.wait_for_function("sel => { const i = document.querySelector(sel); return i && i.complete && i.naturalWidth > 0; }",
                             arg=img, timeout=8000)
    src = t.page.get_attribute(img, "src")
    web_server._attachment_registry.clear()            # what a restart does to the bridge's memory
    status = t.page.evaluate("async u => (await fetch(u)).status", src)
    assert status == 200, f"the picture's link stopped working after a restart ({status})"
    t.open(B)
    t.open(A)
    assert t.page.get_attribute(img, "src") == src, "same picture, same link"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    import uvicorn
    from playwright.sync_api import sync_playwright

    port = _free_port()
    app, core, demo, password = staging.build_app(port)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.1)
    base = f"http://127.0.0.1:{port}"
    failed = []
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=not args.headed)
        page = browser.new_page()
        t = Ctx(page, demo, core, base)
        page.on("pageerror", lambda e: t.problems.append(f"page error: {e}"))
        page.goto(base + "/")
        page.evaluate("pw => { const i = document.getElementById('pw-input'); i.value = pw; i.closest('form').submit(); }", password)
        page.wait_for_selector(".chat-item", timeout=15000)
        page.wait_for_selector("#status-dot.connected", state="attached", timeout=10000)
        for fn in CHECKS:
            if args.only and args.only not in fn.__name__:
                continue
            start, seen = time.time(), len(t.problems)
            known = getattr(fn, "known_issue", "")
            try:
                fn(t)
                new = t.problems[seen:]
                if new:
                    raise AssertionError("; ".join(new))
                print(f"  ok    {fn.__name__}  ({time.time() - start:.1f}s)"
                      + ("   <-- known issue now PASSES: make it a plain @check" if known else ""), flush=True)
            except Exception as e:
                if known:
                    del t.problems[seen:]
                    print(f"  known {fn.__name__}: {known}", flush=True)
                    continue
                failed.append(fn.__name__)
                msg = str(e).strip().splitlines()[0] if str(e).strip() else traceback.format_exc().splitlines()[-1]
                print(f"  FAIL  {fn.__name__}: {msg[:300]}", flush=True)
                try:
                    os.makedirs(staging.STAGING, exist_ok=True)
                    page.screenshot(path=os.path.join(staging.STAGING, f"fail-{fn.__name__}.png"))
                except Exception:
                    pass
        browser.close()
    server.should_exit = True
    ran = len([f for f in CHECKS if not args.only or args.only in f.__name__])
    print(f"smoke: {ran - len(failed)}/{ran} passed" + (f"; FAILED: {', '.join(failed)}" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
