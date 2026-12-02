#!/bin/sh
# Put the live bridge back on an earlier build.
#
#   scripts/rollback.sh              # list the builds you can go back to
#   scripts/rollback.sh live-135     # go back to that one
#
# Makes one new commit on main whose files are exactly that build's (history
# is kept, nothing is force-pushed), then restarts the bridge. The build
# number still goes up, so open pages reload onto the restored code.
set -eu
cd "$(dirname "$0")/.."
LABEL=com.studiox.imessage-webbridge
if [ $# -ne 1 ]; then
  echo "builds you can roll back to:"; git tag -l 'live-*' 'stable-*' --sort=-creatordate --format='  %(refname:short)  %(subject)' | head -15; exit 0
fi
TARGET=$1
git rev-parse -q --verify "$TARGET^{commit}" >/dev/null || { echo "rollback: no such build: $TARGET"; exit 1; }
[ "$(git rev-parse --abbrev-ref HEAD)" = "main" ] || { echo "rollback: not on main"; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "rollback: uncommitted changes"; git status --short; exit 1; }
# Make every tracked file exactly what it was in that build (files added
# since are removed), except the build number, which keeps counting up,
# and scripts/ (so deploy and rollback stay available).
git restore --source="$TARGET" --staged --worktree -- .
git restore --source=HEAD --staged --worktree -- VERSION scripts .gitignore   # keep the tooling itself
if git diff --cached --quiet; then echo "rollback: main already matches $TARGET"; exit 0; fi
git commit -q -m "Roll back to $TARGET" && echo "rollback: main now holds $TARGET's files as build $(tr -d '[:space:]' < VERSION)"
[ -n "${ROLLBACK_DRY_RUN:-}" ] && { echo "rollback: dry run, not pushing or restarting"; exit 0; }
git push -q origin main
launchctl kickstart -k "gui/$(id -u)/$LABEL"
NEW=$(tr -d '[:space:]' < VERSION)
for i in $(seq 1 20); do
  GOT=$(curl -s --max-time 2 http://127.0.0.1:8080/api/version | sed -n 's/.*"build":"\([0-9]*\)".*/\1/p' || true)
  [ "$GOT" = "$NEW" ] && { echo "rollback: live bridge is on build $NEW ($TARGET's code)"; exit 0; }
  sleep 1
done
echo "rollback: the bridge did not come back; check logs/stderr.log"; exit 1
