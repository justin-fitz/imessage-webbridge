# Operating the bridge

## How it fits together

- **chat.db is the record.** The bridge only reads it. Everything a page shows
  comes from `GET /api/chats/<id>/messages`, which is always the server's
  current answer.
- **Live events are hints.** The poller pushes new messages for speed, and the
  `ChangeWatcher` pushes `chat_changed` whenever anything about a conversation
  differs (new message, tapback, edit, unsend, receipt, error, deletion). The
  page then re-fetches the open conversation and reconciles. It also does so
  every 20 seconds, on reconnect and when the tab comes back, so a lost event
  costs at most a short delay.
- **Sends go through Messages by AppleScript**, which gives no receipt. A send
  is confirmed by finding its own row in chat.db (matched by text, claimed so
  it isn't used twice). If Messages doesn't answer in time the send is
  *unconfirmed*, not failed: chat.db is watched for it. The bridge never
  retries a send after anything other than "chat not found" (-1728).
- **Health.** `HealthMonitor` checks that Messages answers and that chat.db is
  being read; pages show a banner while either is down. Pages report their own
  problems to the log as `[IMSG-PAGE]`.

## Limits that come from Messages itself (macOS 27)

- Only the ~220 most recently active chats are reachable by AppleScript. An
  older group is loaded first by opening it (`messages://open?groupid=…`).
- There is no scripting call to create a group. A brand-new set of people
  needs the compose window and a key press, which needs Accessibility for
  `runtime/bin/python3.14` and an unlocked screen.

## Changing it

    venv-brew/bin/python scripts/staging.py        # a copy on :8099, demo data, pretend Messages
    venv-brew/bin/python scripts/smoke.py          # drive that copy in Chrome; must pass
    scripts/deploy.sh                              # tests + smoke, tag the old build, restart live
    scripts/rollback.sh                            # list builds; `scripts/rollback.sh live-137` goes back

Work in a git worktree, not the main checkout: the live service runs from it.
`deploy.sh` refuses to touch the live bridge unless the unit tests and the
browser smoke test pass. Every deploy tags the build it replaces as
`live-<n>`.

## Logs

`logs/stdout.log` (dated; rotates at 20 MB, three kept). Useful prefixes:
`[IMSG-SEND]`, `[IMSG-GROUP]`, `[IMSG-POLL]`, `[IMSG-HEALTH]`, `[IMSG-PAGE]`.
