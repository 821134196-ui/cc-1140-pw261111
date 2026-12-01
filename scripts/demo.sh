#!/usr/bin/env bash
# End-to-end walkthrough against a real HTTP deployment target.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"
export PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}"

WORK="$(mktemp -d)"
PORT="${DEPLOYC_PORT:-$(python3 - <<'PY'
import socket
s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()
PY
)}"
LEDGER="$WORK/ledger"
STATE="$WORK/target-state.json"
TARGET="http://127.0.0.1:$PORT"

cleanup() {
  [[ -n "${SERVER_PID:-}" ]] && kill "$SERVER_PID" 2>/dev/null || true
  wait "${SERVER_PID:-}" 2>/dev/null || true
  echo
  echo "workspace kept at $WORK"
}
trap cleanup EXIT

dc() { python3 -m deployc --ledger "$LEDGER" "$@"; }

echo "== starting deployment target on $TARGET"
python3 -m deployc.server --port "$PORT" --state "$STATE" --quiet &
SERVER_PID=$!
for _ in $(seq 1 50); do
  if python3 -c "import sys, urllib.request; urllib.request.urlopen('$TARGET/v1/health', timeout=1)" 2>/dev/null; then
    break
  fi
  sleep 0.1
done

TEMPLATE=examples/templates/base-v2.yaml
BASE=examples/templates/base-v1.yaml

echo
echo "== 1. conflicts with their real sources (strict policy fails on the prod lock)"
set +e
dc explain --template "$TEMPLATE" --base "$BASE" --env-file examples/envs/test.yaml
echo "  test env exit=$?"
dc explain --template "$TEMPLATE" --base "$BASE" --env-file examples/envs/prod.yaml
echo "  prod env exit=$?"
set -e

echo
echo "== 2. direct re-apply vs three-way merge, same inputs"
dc compare --template "$TEMPLATE" --base "$BASE" --env-file examples/envs/prod.yaml

echo
echo "== 3. publish immutably (test, then prod)"
dc publish --template "$TEMPLATE" --base "$BASE" --env-file examples/envs/test.yaml \
  --env test --policy env-wins
dc publish --template "$TEMPLATE" --base "$BASE" --env-file examples/envs/prod.yaml \
  --env prod --policy env-wins

echo
echo "== 4. deploy the prod artifact, then interrupt a release"
dc deploy A0002 --target "$TARGET"
# A second, semantically different artifact for the same env.
dc publish --template "$TEMPLATE" --base "$BASE" --env-file examples/envs/prod.yaml \
  --env prod --policy template-wins
dc deploy A0003 --target "$TARGET"

echo
echo "== 5. roll back using the ORIGINAL artifact number A0002"
dc rollback --env prod --artifact A0002 --target "$TARGET"
dc verify --env prod --target "$TARGET"

echo
echo "== 6. prove the old config re-renders byte-identically from A0002 alone"
dc re-render A0002 | tail -3

echo
echo "== 7. readback catches a tampered deployment"
python3 - "$TARGET" "$LEDGER" <<'PY'
import json, sys, urllib.request
target, ledger = sys.argv[1], sys.argv[2]
config = json.loads(open(f"{ledger}/artifacts/A0002.json").read())["config"]
config["app"]["replicas"] = 99
payload = json.dumps({"env": "prod", "config": config, "release": "R-tamper"}).encode()
req = urllib.request.Request(target + "/v1/deploy", data=payload,
                             headers={"Content-Type": "application/json"}, method="POST")
urllib.request.urlopen(req).read()
print("  deployed a tampered config")
PY
set +e
dc verify --env prod --target "$TARGET"
echo "  verify exit=$? (expected 4)"
set -e
