#!/usr/bin/env bash
# Scripted end-to-end run: mock model + local git host, no network, no GitHub.
#   scripts/ci/e2e_mock.sh            # build (if needed), boot, run, assert, tear down
#   KEEP=1 scripts/ci/e2e_mock.sh     # leave the stack up for inspection
#   SQ_E2E_SCENARIO=health_endpoint   # fixture file in scripts/dev/scenarios/
#   DOCKER="sudo docker" DOCKER_COMPOSE="sudo docker compose"   # when docker needs sudo
set -euo pipefail
cd "$(dirname "$0")/../.."
DC="${DOCKER_COMPOSE:-docker compose} -p ${SQ_E2E_PROJECT:-sqe2e} -f docker-compose.yml -f docker-compose.e2e.yml${SQ_E2E_EXTRA_COMPOSE:+ -f $SQ_E2E_EXTRA_COMPOSE} --profile builder"
if [ ! -f .env ]; then
  cp .env.example .env
  sed -i "s/^ADMIN_WEB_TOKEN=.*/ADMIN_WEB_TOKEN=e2e-$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')/" .env
  sed -i "s/^ADMIN_JWT_SECRET=.*/ADMIN_JWT_SECRET=$(od -An -tx1 -N32 /dev/urandom | tr -d ' \n')/" .env
fi
# the builder token: from .env when set there, else a fresh one for this run
if [ -z "${SQ_BUILDER_TOKEN:-}" ]; then
  SQ_BUILDER_TOKEN=$(sed -n 's/^SQ_BUILDER_TOKEN=//p' .env | tail -1)
  if [ -z "$SQ_BUILDER_TOKEN" ]; then
    SQ_BUILDER_TOKEN="e2e-$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')"
    # also into .env: compose run through sudo may not see this shell's environment
    if grep -q '^SQ_BUILDER_TOKEN=' .env; then sed -i "s/^SQ_BUILDER_TOKEN=.*/SQ_BUILDER_TOKEN=$SQ_BUILDER_TOKEN/" .env
    else echo "SQ_BUILDER_TOKEN=$SQ_BUILDER_TOKEN" >> .env; fi
  fi
fi
export SQ_BUILDER_TOKEN
export AGENT_PORT=${AGENT_PORT:-18000} ADMIN_PORT=${ADMIN_PORT:-13002}
if ! ${DOCKER:-docker} image inspect squad-core/agent:local >/dev/null 2>&1; then
  $DC build migrate
fi
if ! ${DOCKER:-docker} image inspect squad-core/builder:local >/dev/null 2>&1; then
  $DC build builder
fi
$DC up -d postgres redis mock
$DC up -d --no-build migrate agent worker
# after agent/worker: the shared volume is initialised from the agent image (owned by the app user)
$DC up -d --no-build builder
for i in $(seq 1 60); do
  $DC exec -T agent curl -fsS http://localhost:8000/health >/dev/null 2>&1 && break
  sleep 3
done
for i in $(seq 1 60); do
  $DC exec -T builder curl -fsS http://localhost:8500/healthz >/dev/null 2>&1 && break
  sleep 2
done
rc=0
# SQ_E2E_DRIVER: another driver in scripts/ (e.g. "bench/bench_driver.py --models mock_local/mock-model")
# shellcheck disable=SC2086
$DC exec -T agent python /opt/squad-scripts/${SQ_E2E_DRIVER:-ci/e2e_mock_driver.py} | tee "${SQ_E2E_LOG:-/dev/null}" || rc=${PIPESTATUS[0]}
if [ "${KEEP:-0}" != "1" ]; then $DC down -v >/dev/null 2>&1 || true; fi
exit $rc
