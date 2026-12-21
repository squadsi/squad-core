#!/usr/bin/env bash
# Build the builder image locally (no Claude Code CLI) and prove a sandboxed
# build + test run through POST /run. No host Docker socket is mounted.
#   scripts/ci/builder_smoke.sh             # build (if missing) + run + assert
#   REBUILD=1 scripts/ci/builder_smoke.sh   # force an image rebuild
set -euo pipefail
cd "$(dirname "$0")/../.."
IMG=${BUILDER_IMAGE:-squad-core/builder:local}
DOCKER=${DOCKER:-docker}
if [ "${REBUILD:-0}" = "1" ] || ! $DOCKER image inspect "$IMG" >/dev/null 2>&1; then
  $DOCKER build --build-arg INSTALL_CLAUDE_CODE=0 --build-arg INSTALL_AWSCLI=0 -t "$IMG" services/builder
fi
TOKEN="smoke-$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')"
NAME=sq-builder-smoke
$DOCKER rm -f "$NAME" >/dev/null 2>&1 || true
$DOCKER volume rm -f sq-builder-smoke-ws >/dev/null 2>&1 || true
$DOCKER volume create sq-builder-smoke-ws >/dev/null
$DOCKER run -d --name "$NAME" -e SQ_BUILDER_TOKEN="$TOKEN" -e WORKSPACES_ROOT=/workspaces \
  -v sq-builder-smoke-ws:/workspaces --ulimit core=0 "$IMG" >/dev/null
trap '$DOCKER rm -f "$NAME" >/dev/null 2>&1; $DOCKER volume rm -f sq-builder-smoke-ws >/dev/null 2>&1' EXIT
for i in $(seq 1 60); do
  $DOCKER exec "$NAME" curl -fsS http://localhost:8500/healthz >/dev/null 2>&1 && break; sleep 2
done
# a tiny project in the workspace (written by the server user, like the agent's clone)
$DOCKER exec "$NAME" sh -c 'mkdir -p /workspaces/demo/tests && cd /workspaces/demo &&
  printf "def add(a, b):\n    return a + b\n" > calc.py &&
  printf "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n" > tests/test_calc.py &&
  chmod -R a+rwX /workspaces/demo'
run() {  # run <json-body> -> response JSON
  $DOCKER exec -i "$NAME" curl -sS -X POST http://localhost:8500/run -H "Authorization: Bearer $TOKEN" \
    -H 'Content-Type: application/json' --data-binary @-
}
q() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }
pass=0; fail=0
check() { if [ "$2" = "$3" ]; then echo "PASS $1"; pass=$((pass+1)); else echo "FAIL $1 (got '$2', want '$3')"; fail=$((fail+1)); fi; }

echo "== /healthz"; $DOCKER exec "$NAME" curl -fsS http://localhost:8500/healthz | head -c 400; echo
echo "== unauthenticated /run is refused"
code=$($DOCKER exec "$NAME" curl -s -o /dev/null -w '%{http_code}' -X POST http://localhost:8500/run \
  -H 'Content-Type: application/json' -d '{"command":"id","cwd":"/workspaces/demo"}')
check "no token -> 401" "$code" "401"
echo "== build + test (python -m compileall + pytest) through /run"
out=$(printf '%s' '{"command":"python -m compileall -q . && python -m pytest -q tests","cwd":"/workspaces/demo","timeout":120}' | run)
echo "$out" | q 'd["stdout"][-300:]'
check "build+test ok" "$(echo "$out" | q 'd["ok"]')" "True"
echo "== the child is demoted (not root, no docker group)"
out=$(printf '%s' '{"command":"id -u; id -G","cwd":"/workspaces/demo"}' | run)
echo "$out" | q 'd["stdout"].strip()'
check "uid != 0" "$(echo "$out" | q 'd["stdout"].split()[0] != "0"')" "True"
echo "== the child cannot see the builder token"
out=$(printf '%s' '{"command":"env | grep -c SQ_BUILDER_TOKEN || true","cwd":"/workspaces/demo"}' | run)
check "token not in child env" "$(echo "$out" | q 'd["stdout"].strip()')" "0"
echo "== cwd outside the workspace is refused"
code=$(printf '%s' '{"command":"ls","cwd":"/etc"}' | $DOCKER exec -i "$NAME" curl -s -o /dev/null -w '%{http_code}' \
  -X POST http://localhost:8500/run -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' --data-binary @-)
check "cwd /etc -> 400" "$code" "400"
echo "== no Docker daemon reachable from a child (socket not mounted)"
out=$(printf '%s' '{"command":"test -S /var/run/docker.sock && echo yes || echo no","cwd":"/workspaces/demo"}' | run)
check "no docker.sock" "$(echo "$out" | q 'd["stdout"].strip()')" "no"
echo "== timeout kills the process group"
out=$(printf '%s' '{"command":"sleep 300 & sleep 300","cwd":"/workspaces/demo","timeout":3}' | run)
check "timed_out" "$(echo "$out" | q 'd["timed_out"]')" "True"
echo "RESULT pass=$pass fail=$fail"
[ "$fail" = "0" ]
