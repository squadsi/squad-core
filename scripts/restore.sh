#!/usr/bin/env bash
# restore.sh — restore a SquadCode backup produced by scripts/backup.sh
#
# Usage:
#   ./scripts/restore.sh ./backups/squadcode_20261019T120000Z.sql.gz
#   ./scripts/restore.sh s3://my-bucket/squadcode/pg/squadcode_20261019T120000Z.sql.gz
#
# Env vars:
#   DATABASE_URL     required  TARGET database (restore into a scratch DB first!)
#   RESTORE_CONFIRM  optional  set to the target host name to skip the prompt
#
# Safety:
#   * The dump is fully validated (sha256 if present, gzip integrity, the
#     "dump complete" trailer) BEFORE anything in the target is touched.
#   * DROP SCHEMA public + the restore run in ONE transaction with
#     ON_ERROR_STOP: any error rolls the target back to its previous state.
#   * The connection string (password) is never printed.
#   * No "alembic stamp": the dump already carries alembic_version.

set -Eeuo pipefail
umask 077

log()  { printf '[restore] %s\n' "$*" >&2; }
fail() { log "ERROR: $*"; exit 1; }

DATABASE_URL="${DATABASE_URL:-}"
SRC="${1:-}"
[[ -n "$DATABASE_URL" ]] || fail "DATABASE_URL is not set"
[[ -n "$SRC" ]] || { log "usage: $0 <file.sql.gz | s3://bucket/key.sql.gz>"; exit 1; }
command -v psql >/dev/null 2>&1 || fail "psql not found"
command -v gzip >/dev/null 2>&1 || fail "gzip not found"

# host part of the URL, without user:password
TARGET_HOST="$(printf '%s' "$DATABASE_URL" | sed -E 's#^[a-z]+://([^@/]*@)?([^/:?]+).*#\2#')"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

LOCAL="$SRC"
if [[ "$SRC" == s3://* ]]; then
    command -v aws >/dev/null 2>&1 || fail "aws CLI not found"
    LOCAL="$WORK/$(basename "$SRC")"
    log "downloading $SRC"
    aws s3 cp --only-show-errors "$SRC" "$LOCAL"
    aws s3 cp --only-show-errors "$SRC.sha256" "$LOCAL.sha256" 2>/dev/null || log "no .sha256 next to the dump"
elif [[ -f "$SRC.sha256" ]]; then
    cp "$SRC.sha256" "$WORK/$(basename "$SRC").sha256"
fi
[[ -f "$LOCAL" ]] || fail "file not found: $LOCAL"

# ── Validate BEFORE touching the target ──────────────────────────────
SUM="$WORK/$(basename "$LOCAL").sha256"
[[ -f "$LOCAL.sha256" ]] && SUM="$LOCAL.sha256"
if [[ -f "$SUM" ]]; then
    want="$(awk '{print $1}' "$SUM")"
    have="$(sha256sum "$LOCAL" | awk '{print $1}')"
    [[ "$want" == "$have" ]] || fail "sha256 mismatch"
    log "sha256 ok"
fi
gzip -t "$LOCAL" || fail "gzip integrity check failed"
gzip -dc "$LOCAL" | tail -n 5 | grep -q 'PostgreSQL database dump complete' \
    || fail "dump is truncated (no 'dump complete' trailer)"
log "dump validated: $(wc -c < "$LOCAL" | tr -d ' ') bytes"

# ── Confirm ──────────────────────────────────────────────────────────
echo "" >&2
echo "  WARNING: this REPLACES the public schema of database host: $TARGET_HOST" >&2
echo "  Restore from: $SRC" >&2
echo "" >&2
if [[ "${RESTORE_CONFIRM:-}" != "$TARGET_HOST" ]]; then
    read -rp "  Type the target host name to confirm: " CONFIRM
    [[ "$CONFIRM" == "$TARGET_HOST" ]] || { log "aborted"; exit 1; }
fi

# ── Restore (single transaction) ─────────────────────────────────────
log "restoring (single transaction, ON_ERROR_STOP)…"
{
    echo "DROP SCHEMA IF EXISTS public CASCADE;"
    echo "CREATE SCHEMA public;"
    gzip -dc "$LOCAL"
} | psql "$DATABASE_URL" -X -q -v ON_ERROR_STOP=1 --single-transaction

log "restore complete"
