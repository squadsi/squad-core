#!/usr/bin/env bash
# Block customer / tenant names, personal identifiers and AWS account ids from entering the tree.
# Usage: scripts/ci/check_denylist.sh [path] [--launch]   (exit 1 on any hit)
# Generic patterns: scripts/ci/denylist.txt; names and ids: scripts/ci/denylist.hashes (hashed,
# so the published repo does not list them). Add a term: scripts/ci/denylist_check.py --hash TERM
# --launch also enforces the public-release entries (personal names, internal hosts, hosted URLs).
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$here/denylist_check.py" "$@"
