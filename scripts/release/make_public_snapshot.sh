#!/usr/bin/env bash
# make_public_snapshot.sh — build the public squad-core repository as ONE orphan commit.
#
# Takes the tree of a commit of this (private) repository, byte for byte, minus the internal-only
# paths listed in scripts/release/public-exclude.txt (read from that commit; e.g. STATUS.md and
# docs/status/ — internal dev logs, they stay on main), and commits it with no history and neutral
# metadata in a SEPARATE local clone. Nothing is pushed unless --push is given,
# and --push only runs after every check passed. The source repository is never modified.
#
# Usage:
#   scripts/release/make_public_snapshot.sh [--from COMMIT] [--out DIR] [--push URL [--push-ref main]]
#                                           [--author-name NAME] [--author-email EMAIL]
#                                           [--message MSG] [--date ISO8601] [--strict-launch] [--force]
# Defaults: --from HEAD of this repository, --out ~/scratch/squad-core-public,
#           author "squadsi" <squad-core@noreply.invalid>, message "squad-core initial public release",
#           date = now (UTC), push = none.
#
# Checks (exit 1 if one fails; the snapshot is left in place for inspection):
#   1. exactly one commit, no parents; the tree == the source tree minus the excluded paths (the only
#      difference to the source commit is deleting excluded files; no excluded path is left)
#   2. commit metadata (author, committer, message) has no owner login / personal e-mail / denylisted term
#   3. gitleaks (git history + working tree) with the repository's .gitleaks.toml: 0 findings
#   4. denylist (scripts/ci/denylist_check.py): clean
#   5. public-release scan (denylist_check.py --launch; exceptions only via scripts/ci/denylist.allow):
#      reported; fails the run only with --strict-launch
#   6. the object store holds only the snapshot's objects (no source history copied)
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
FROM="HEAD"
OUT="${HOME}/scratch/squad-core-public"
PUSH_URL=""
PUSH_REF="main"
AUTHOR_NAME="squadsi"
AUTHOR_EMAIL="squad-core@noreply.invalid"
MESSAGE="squad-core initial public release"
DATE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
STRICT_LAUNCH=0
FORCE=0

die() { echo "make_public_snapshot: $*" >&2; exit 2; }
while [ $# -gt 0 ]; do
  case "$1" in
    --from) FROM="${2:?}"; shift 2 ;;
    --out) OUT="${2:?}"; shift 2 ;;
    --push) PUSH_URL="${2:?}"; shift 2 ;;
    --push-ref) PUSH_REF="${2:?}"; shift 2 ;;
    --author-name) AUTHOR_NAME="${2:?}"; shift 2 ;;
    --author-email) AUTHOR_EMAIL="${2:?}"; shift 2 ;;
    --message) MESSAGE="${2:?}"; shift 2 ;;
    --date) DATE="${2:?}"; shift 2 ;;
    --strict-launch) STRICT_LAUNCH=1; shift ;;
    --force) FORCE=1; shift ;;
    -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
    *) die "unknown argument: $1 (see --help)" ;;
  esac
done

case "$OUT" in /tmp/*|/var/tmp/*) die "--out must not be under /tmp (keep release material out of tmp)";; esac
SHA="$(git -C "$SRC" rev-parse --verify "${FROM}^{commit}")" || die "no such commit: $FROM"
SRC_TREE="$(git -C "$SRC" rev-parse "${SHA}^{tree}")"

if [ -e "$OUT" ]; then
  [ "$FORCE" = 1 ] || die "$OUT exists (use --force to rebuild it)"
  [ -f "$OUT/.git/squad-public-snapshot" ] || die "$OUT was not made by this script; refusing to replace it"
  rm -rf -- "$OUT"
fi
mkdir -p "$OUT"
cd "$OUT"
git init -q -b main .
: > .git/squad-public-snapshot
git config user.name "$AUTHOR_NAME"
git config user.email "$AUTHOR_EMAIL"
git config commit.gpgsign false

# Bring in the source objects, take the tree minus the excluded paths, commit it with no parent.
git fetch -q --no-tags "$SRC" "$SHA"
[ "$(git rev-parse "FETCH_HEAD^{tree}")" = "$SRC_TREE" ] || die "fetched tree differs from the source"
EXCLUDES=()
while IFS= read -r line; do
  line="${line%%#*}"; line="$(printf '%s' "$line" | tr -d '[:space:]')"
  [ -n "$line" ] && EXCLUDES+=("$line")
done < <(git show "$SHA:scripts/release/public-exclude.txt" 2>/dev/null || true)
IDX="$OUT/.git/snapshot-index"
GIT_INDEX_FILE="$IDX" git read-tree "$SRC_TREE"
if [ ${#EXCLUDES[@]} -gt 0 ]; then
  GIT_INDEX_FILE="$IDX" git rm -r -q --cached --ignore-unmatch -- "${EXCLUDES[@]}" >/dev/null
fi
PUB_TREE="$(GIT_INDEX_FILE="$IDX" git write-tree)"
rm -f "$IDX"
NEW="$(GIT_AUTHOR_NAME="$AUTHOR_NAME" GIT_AUTHOR_EMAIL="$AUTHOR_EMAIL" GIT_AUTHOR_DATE="$DATE" \
       GIT_COMMITTER_NAME="$AUTHOR_NAME" GIT_COMMITTER_EMAIL="$AUTHOR_EMAIL" GIT_COMMITTER_DATE="$DATE" \
       git commit-tree "$PUB_TREE" -m "$MESSAGE")"
git update-ref refs/heads/main "$NEW"
# Every difference to the source must be the deletion of an excluded path.
is_excluded() { local e; for e in "${EXCLUDES[@]}"; do
  if [ "$1" = "$e" ] || { [ "${e%/}" != "$e" ] && [ "${1#"$e"}" != "$1" ]; }; then return 0; fi; done; return 1; }
DIFF_BAD=0; EXCL_N=0
while IFS=$'\t' read -r st path; do
  if [ "$st" = D ] && is_excluded "$path"; then EXCL_N=$((EXCL_N + 1)); else DIFF_BAD=$((DIFF_BAD + 1)); fi
done < <(git diff --no-renames --name-status "$SHA" "$NEW")
LEFT=0
for e in "${EXCLUDES[@]}"; do [ -n "$(git ls-tree -r --name-only "$NEW" -- "$e")" ] && LEFT=1; done
# Drop the source history from this clone: only the snapshot's objects remain.
rm -f .git/FETCH_HEAD
git reflog expire --expire=now --all
git gc -q --prune=now
git reset -q --hard main

FAIL=0
REPORT="$OUT.report.txt"
: > "$REPORT"
say() { echo "$*" | tee -a "$REPORT"; }
check() { if [ "$2" = 0 ]; then say "PASS  $1"; else say "FAIL  $1"; FAIL=1; fi; }

say "squad-core public snapshot — $(date -u +%Y-%m-%dT%H:%M:%SZ)"
say "source commit: $SHA  tree: $SRC_TREE"
say "snapshot:      $OUT  commit: $NEW"

COUNT="$(git rev-list --count --all)"
PARENTS="$(git rev-list --parents -n1 main | wc -w)"
r=0; [ "$COUNT" = 1 ] && [ "$PARENTS" = 1 ] || r=1; check "1 commit, no parent (count=$COUNT)" $r
r=0; [ "$DIFF_BAD" = 0 ] && [ "$LEFT" = 0 ] || r=1
check "tree = source minus excluded paths ($EXCL_N files removed: ${EXCLUDES[*]:-none}; other differences: $DIFF_BAD)" $r
say "files in snapshot: $(git ls-tree -r --name-only main | wc -l)"

OBJS="$(git count-objects -v | awk '/^count:|^in-pack:/ {s+=$2} END {print s}')"
REACH="$(git rev-list --objects --all | wc -l)"
r=0; [ "$OBJS" = "$REACH" ] || r=1; check "object store = snapshot objects only ($REACH objects, store $OBJS)" $r

META="$(git log -1 --format='%an%n%ae%n%cn%n%ce%n%B' main)"
MD="$OUT.meta-scan"; rm -rf -- "$MD"; mkdir -p "$MD/scripts/ci"
cp scripts/ci/denylist.txt scripts/ci/denylist.hashes scripts/ci/denylist_check.py "$MD/scripts/ci/"
printf '%s\n' "$META" > "$MD/commit-metadata.txt"
r=0
printf '%s\n' "$META" | grep -qiE '@(gmail|googlemail|hotmail|outlook|yahoo|icloud|proton(mail)?)\.' && r=1
python3 "$MD/scripts/ci/denylist_check.py" "$MD" --launch >/dev/null || r=1
check "commit metadata: no owner login / personal e-mail / denylisted term" $r
rm -rf -- "$MD"

if command -v gitleaks >/dev/null; then
  r=0; gitleaks git --no-banner --redact --config .gitleaks.toml --exit-code 1 . >>"$REPORT" 2>&1 || r=1
  check "gitleaks git (history)" $r
  r=0; gitleaks dir --no-banner --redact --config .gitleaks.toml --exit-code 1 . >>"$REPORT" 2>&1 || r=1
  check "gitleaks dir (tree)" $r
else
  say "FAIL  gitleaks not installed"; FAIL=1
fi

r=0; python3 scripts/ci/denylist_check.py . >>"$REPORT" 2>&1 || r=1; check "denylist (CI scope)" $r
if python3 scripts/ci/denylist_check.py . --launch --max 0 > "$OUT.launch-scan.txt" 2>&1; then
  say "PASS  public-release scan (--launch)"
  grep '^denylist (launch): allowlisted' "$OUT.launch-scan.txt" | tee -a "$REPORT" || true
else
  N="$(grep -c ': \(pattern match\|denylisted term\)' "$OUT.launch-scan.txt" || true)"
  F="$(grep ': \(pattern match\|denylisted term\)' "$OUT.launch-scan.txt" | cut -d: -f1 | sort -u | wc -l)"
  if [ "$STRICT_LAUNCH" = 1 ]; then say "FAIL  public-release scan: $N hits in $F files ($OUT.launch-scan.txt)"; FAIL=1
  else say "WARN  public-release scan: $N hits in $F files ($OUT.launch-scan.txt; --strict-launch makes this fatal)"; fi
fi

if [ "$FAIL" != 0 ]; then
  say "RESULT: FAILED — not pushed. Snapshot kept at $OUT for inspection."
  exit 1
fi
if [ -z "$PUSH_URL" ]; then
  say "RESULT: OK (dry run) — nothing pushed. To publish after approval:"
  say "  git -C $OUT push <public-repo-url> main:$PUSH_REF"
  exit 0
fi
say "pushing main -> $PUSH_URL ($PUSH_REF)"
git push "$PUSH_URL" "main:refs/heads/$PUSH_REF"
say "RESULT: OK — pushed."
