#!/usr/bin/env bash
# Re-lock (or --check) every Python service's fully pinned, hashed lock file.
#
#   scripts/deps/lock.sh            # rewrite locks after editing a requirements*.txt
#   scripts/deps/lock.sh --check    # CI: fail if any requirements*.txt and its lock drifted
#   scripts/deps/lock.sh --upgrade-package litellm==1.106.0   # bump ONE dep (passed to uv)
#
# Existing pins are kept (uv prefers the versions already in the output file) —
# nothing moves unless a requirements*.txt changed or --upgrade-package says so.
# Targets mirror the production base images (see each Dockerfile FROM line):
#   agent, builder : python:3.11.17-slim-trixie   (CPython 3.11.17, glibc 2.41, amd64)
#   browser        : playwright/python:v1.48.0-jammy (CPython 3.10.12, glibc 2.35, amd64)
# Docs: docs/ops/dependencies.md
set -euo pipefail

UV_VERSION="0.13.1"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

MODE="write"
EXTRA=()
while [ $# -gt 0 ]; do
  case "$1" in
    --check) MODE="check"; shift ;;
    --upgrade-package|-P) EXTRA+=(--upgrade-package "$2"); shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found — install it: pip install uv==${UV_VERSION}" >&2
  exit 2
fi
have="$(uv --version | awk '{print $2}')"
if [ "$have" != "$UV_VERSION" ]; then
  echo "warning: uv $have != pinned $UV_VERSION (lock output may differ cosmetically)" >&2
fi

PY311=(--python-version 3.11.17 --python-platform x86_64-manylinux_2_36)
PY310=(--python-version 3.10.12 --python-platform x86_64-manylinux_2_35)
COMMON=(--generate-hashes --no-strip-extras --quiet --custom-compile-command "scripts/deps/lock.sh")

# name|dir|output|python-target|inputs...
compile() {
  local dir="$1" out="$2" target="$3"; shift 3
  local -a tgt
  if [ "$target" = "py310" ]; then tgt=("${PY310[@]}"); else tgt=("${PY311[@]}"); fi
  if [ "$MODE" = "check" ]; then
    local tmp; tmp="$(mktemp -d)"
    cp "$dir/$out" "$tmp/$out"
    (cd "$dir" && uv pip compile "$@" "${tgt[@]}" "${COMMON[@]}" -o "$tmp/$out")
    if ! python3 "$ROOT/scripts/deps/compare_locks.py" "$dir/$out" "$tmp/$out"; then
      echo "::error file=$dir/$out::$dir/$out is out of date with its requirements — run scripts/deps/lock.sh and commit the result" >&2
      DRIFT=1
    else
      echo "ok   $dir/$out"
    fi
    rm -rf "$tmp"
  else
    (cd "$dir" && uv pip compile "$@" "${tgt[@]}" "${COMMON[@]}" "${EXTRA[@]}" -o "$out")
    echo "wrote $dir/$out"
  fi
}

DRIFT=0
compile services/agent   requirements.lock      py311 requirements.txt
compile services/agent   requirements-test.lock py311 requirements.txt requirements-test.txt -c requirements.lock
compile services/builder requirements.lock      py311 requirements.txt requirements-test-tools.txt
compile services/browser requirements.lock      py310 requirements.txt

if [ "$MODE" = "check" ] && [ "$DRIFT" != 0 ]; then
  exit 1
fi
