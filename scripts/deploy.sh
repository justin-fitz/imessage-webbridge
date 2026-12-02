#!/bin/sh
# Deploy what is committed on main: test, smoke-test in a browser on the
# staging copy, tag the build being replaced, restart the live bridge, and
# check it came back on the new build. Stops before touching the live bridge
# if anything fails.
#
#   scripts/deploy.sh            # from the main checkout, with main up to date
set -eu
cd "$(dirname "$0")/.."
LABEL=com.studiox.imessage-webbridge
PY=venv-brew/bin/python

[ "$(git rev-parse --abbrev-ref HEAD)" = "main" ] || { echo "deploy: not on main"; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "deploy: uncommitted changes"; git status --short; exit 1; }

RUNNING=$(curl -s --max-time 3 http://127.0.0.1:8080/api/version | sed -n 's/.*"build":"\([0-9]*\)".*/\1/p')
NEW=$(tr -d '[:space:]' < VERSION)
echo "deploy: live is build ${RUNNING:-?}, deploying build $NEW"

echo "deploy: unit tests"
$PY -m pytest -q tests > /tmp/imsg-deploy-tests.$$ 2>&1 || { tail -30 /tmp/imsg-deploy-tests.$$; rm -f /tmp/imsg-deploy-tests.$$; echo "deploy: unit tests failed; live bridge untouched"; exit 1; }
tail -1 /tmp/imsg-deploy-tests.$$; rm -f /tmp/imsg-deploy-tests.$$

echo "deploy: browser smoke test on staging"
$PY scripts/smoke.py || { echo "deploy: smoke test failed; live bridge untouched"; exit 1; }

# What was live until now, by the commit that set its build number.
if [ -n "${RUNNING:-}" ] && [ "$RUNNING" != "$NEW" ]; then
  PREV=$(git log --format=%H -n 200 -- VERSION | while read -r c; do
           [ "$(git show "$c:VERSION" | tr -d '[:space:]')" = "$RUNNING" ] && { echo "$c"; break; }; done)
  [ -n "$PREV" ] && git tag -f "live-$RUNNING" "$PREV" >/dev/null && echo "deploy: tagged live-$RUNNING (roll back with scripts/rollback.sh live-$RUNNING)"
fi

git push -q origin main --tags 2>/dev/null || git push -q origin main
launchctl kickstart -k "gui/$(id -u)/$LABEL"
for i in $(seq 1 20); do
  GOT=$(curl -s --max-time 2 http://127.0.0.1:8080/api/version | sed -n 's/.*"build":"\([0-9]*\)".*/\1/p' || true)
  [ "$GOT" = "$NEW" ] && { echo "deploy: live bridge is on build $NEW"; exit 0; }
  sleep 1
done
echo "deploy: the bridge did not come back on build $NEW (got '${GOT:-nothing}'); check logs/stderr.log"; exit 1
