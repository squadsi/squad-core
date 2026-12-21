#!/usr/bin/env bash
# P0-12 benchmark: the same task set (scripts/bench/tasks.json) on every model.
#
#   scripts/bench/run_bench.sh                                  # mock model (free, offline) — proves the harness
#   scripts/bench/run_bench.sh --models deepseek_direct/deepseek-v4-flash,anthropic_api/claude-sonnet-5-5
#                                                               # real models: needs keys in .env, network,
#                                                               # and SQ_BENCH_ALLOW_PAID=1 (spends money)
#
# Boots the e2e stack (docker-compose.e2e.yml: mock model, local git host, builder), runs
# bench_driver.py in the agent container and writes:
#   ${SQ_BENCH_OUT:-docs/status/bench}/bench-<date>.json   rows: model, task, status, verdict, check,
#                                                          seconds, tokens, cost_usd
#   ${SQ_BENCH_OUT:-docs/status/bench}/bench-<date>.md     markdown table (scripts/bench/report.py)
# Real models: the e2e network is internal (no egress); add -f docker-compose.bench-online.yml via
# SQ_E2E_EXTRA_COMPOSE and put the provider keys in .env first.
set -euo pipefail
cd "$(dirname "$0")/../.."
MODELS="mock_local/mock-model"; TASKS="all"
while [ $# -gt 0 ]; do
  case "$1" in
    --models) MODELS="$2"; shift 2 ;;
    --tasks) TASKS="$2"; shift 2 ;;
    *) echo "unknown arg $1" >&2; exit 2 ;;
  esac
done
for m in ${MODELS//,/ }; do
  if [ "${m%%/*}" != "mock_local" ] && [ "${SQ_BENCH_ALLOW_PAID:-0}" != "1" ]; then
    echo "refusing paid model $m: set SQ_BENCH_ALLOW_PAID=1 (and the provider key in .env) to spend real money" >&2
    exit 2
  fi
done
OUT=${SQ_BENCH_OUT:-docs/status/bench}
mkdir -p "$OUT"
stamp=$(date -u +%Y%m%d-%H%M)
log=$(mktemp "${TMPDIR:-/var/tmp}/sqbench.XXXXXX")
export SQ_E2E_DRIVER="bench/bench_driver.py --models $MODELS --tasks $TASKS"
export SQ_E2E_LOG="$log"
rc=0
scripts/ci/e2e_mock.sh || rc=$?
line=$(grep '^BENCH_JSON ' "$log" | tail -1 || true)
if [ -z "$line" ]; then echo "no BENCH_JSON line (driver exit $rc) — see $log" >&2; exit 1; fi
printf '%s\n' "${line#BENCH_JSON }" | python3 -m json.tool > "$OUT/bench-$stamp.json"
python3 scripts/bench/report.py "$OUT/bench-$stamp.json" > "$OUT/bench-$stamp.md"
cat "$OUT/bench-$stamp.md"
echo "wrote $OUT/bench-$stamp.json and $OUT/bench-$stamp.md"
rm -f "$log"
exit $rc
