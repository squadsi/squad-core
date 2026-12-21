#!/usr/bin/env bash
# backup.sh — SquadCode PostgreSQL backup → S3
#
# Designed to run from cron every 6 hours on the prod host (see
# docs/ops/db-backups.md for the exact install steps). Exits NON-ZERO on any
# failure so cron/monitoring can see it.
#
# What it does
#   1. pg_dump (plain SQL, gzip) to a local temp file, using a pg_dump whose
#      major version matches the server's (host binary if new enough, else the
#      official postgres:<major>-alpine image via docker; the EB host has
#      docker but no PostgreSQL client).
#   2. Verifies the dump: gzip integrity + the "dump complete" trailer +
#      a minimum size.
#   3. Uploads dump + .sha256 to s3://$BACKUP_S3_BUCKET/$BACKUP_S3_PREFIX/
#      with server-side encryption, then verifies the object size.
#   4. Prunes local copies (and, optionally, S3 copies) past retention.
#
# Configuration (environment; real env wins over the env file)
#   DATABASE_URL            required  postgres://… connection string
#   BACKUP_S3_BUCKET        required  bucket NAME (no s3:// prefix), unless
#                                     BACKUP_LOCAL_ONLY=1
#   BACKUP_S3_PREFIX        optional  key prefix          (default: squadcode/pg)
#   BACKUP_S3_SSE_KMS_KEY   optional  KMS key id/arn → aws:kms instead of AES256
#   BACKUP_S3_STORAGE_CLASS optional                      (default: STANDARD_IA)
#   BACKUP_S3_RETAIN_DAYS   optional  if set AND BACKUP_S3_PRUNE=1, delete S3
#                                     dumps older than N days. Prefer an S3
#                                     lifecycle rule (see docs) so the host
#                                     needs no s3:DeleteObject.
#   BACKUP_DIR              optional  local staging dir   (default: /var/backups/squadcode)
#   BACKUP_RETAIN_DAYS      optional  local retention     (default: 2)
#   BACKUP_MIN_BYTES        optional  smallest acceptable dump (default: 10240)
#   BACKUP_PG_IMAGE         optional  force a docker image, e.g. postgres:16-alpine
#   BACKUP_HEARTBEAT_URL    optional  pinged on success; "<url>/fail" on failure
#                                     (healthchecks.io-style dead-man switch)
#   BACKUP_ENV_FILE         optional  KEY=VALUE file to read the above from
#                                     (default: /var/app/current/.env, then
#                                     <repo>/.env). Only DATABASE_URL, BACKUP_*
#                                     and AWS_REGION/AWS_DEFAULT_REGION are read;
#                                     the file is parsed, never sourced.
#   BACKUP_LOCAL_ONLY       optional  1 = skip S3 (local testing only)
#
# AWS credentials come from the instance profile (or the usual AWS_* env).

set -Eeuo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"

log()  { printf '%s [backup] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
fail() { log "ERROR: $*"; exit 1; }

# ── Env loading (parse, never source) ────────────────────────────────
load_env_file() {
    local f="$1" line key val
    [[ -r "$f" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        case "$line" in
            DATABASE_URL=*|BACKUP_*=*|AWS_REGION=*|AWS_DEFAULT_REGION=*) ;;
            *) continue ;;
        esac
        key="${line%%=*}"
        val="${line#*=}"
        if [[ "$val" == \"*\" ]]; then val="${val:1:${#val}-2}"; fi
        if [[ "$val" == \'*\' ]]; then val="${val:1:${#val}-2}"; fi
        if [[ -z "${!key:-}" ]]; then export "$key=$val"; fi
    done < "$f"
}

if [[ -n "${BACKUP_ENV_FILE:-}" ]]; then
    [[ -r "$BACKUP_ENV_FILE" ]] || fail "BACKUP_ENV_FILE=$BACKUP_ENV_FILE is not readable"
    load_env_file "$BACKUP_ENV_FILE"
else
    load_env_file /var/app/current/.env
    load_env_file "$ROOT_DIR/.env"
fi

DATABASE_URL="${DATABASE_URL:-}"
S3_BUCKET="${BACKUP_S3_BUCKET:-}"
S3_BUCKET="${S3_BUCKET#s3://}"; S3_BUCKET="${S3_BUCKET%%/*}"
S3_PREFIX="${BACKUP_S3_PREFIX:-squadcode/pg}"; S3_PREFIX="${S3_PREFIX%/}"
STORAGE_CLASS="${BACKUP_S3_STORAGE_CLASS:-STANDARD_IA}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/squadcode}"
RETAIN_DAYS="${BACKUP_RETAIN_DAYS:-2}"
MIN_BYTES="${BACKUP_MIN_BYTES:-10240}"
LOCAL_ONLY="${BACKUP_LOCAL_ONLY:-0}"
HEARTBEAT="${BACKUP_HEARTBEAT_URL:-}"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
NAME="squadcode_${TS}.sql.gz"
FINAL="$BACKUP_DIR/$NAME"
PARTIAL="$BACKUP_DIR/.$NAME.partial"

on_exit() {
    local rc=$?
    rm -f "$PARTIAL"
    if [[ $rc -ne 0 ]]; then
        log "BACKUP FAILED (exit $rc)"
        if [[ -n "$HEARTBEAT" ]]; then curl -fsS -m 10 --retry 3 "$HEARTBEAT/fail" >/dev/null 2>&1 || true; fi
    fi
    exit "$rc"
}
trap on_exit EXIT

# ── Validate config ──────────────────────────────────────────────────
[[ -n "$DATABASE_URL" ]] || fail "DATABASE_URL is not set"
if [[ "$LOCAL_ONLY" != "1" ]]; then
    [[ -n "$S3_BUCKET" ]] || fail "BACKUP_S3_BUCKET is not set (set BACKUP_LOCAL_ONLY=1 only for local tests)"
    command -v aws >/dev/null 2>&1 || fail "aws CLI not found"
fi
[[ "$RETAIN_DAYS" =~ ^[0-9]+$ ]] || fail "BACKUP_RETAIN_DAYS must be an integer"
[[ "$MIN_BYTES" =~ ^[0-9]+$ ]] || fail "BACKUP_MIN_BYTES must be an integer"
command -v gzip >/dev/null 2>&1 || fail "gzip not found"
mkdir -p "$BACKUP_DIR"

# One backup at a time.
if command -v flock >/dev/null 2>&1; then
    exec 9>"$BACKUP_DIR/.lock"
    flock -n 9 || fail "another backup is still running"
fi

# ── Pick a pg_dump that can dump this server ─────────────────────────
PG_IMAGE="${BACKUP_PG_IMAGE:-}"
USE_DOCKER=0

pg_run() {  # pg_run <pg_dump|psql> args… (DATABASE_URL passed via env to docker)
    local tool="$1"; shift
    if [[ "$USE_DOCKER" == "1" ]]; then
        docker run --rm -i --network host -e DATABASE_URL -e PGCONNECT_TIMEOUT=15 \
            "$PG_IMAGE" "$tool" "$@"
    else
        PGCONNECT_TIMEOUT=15 "$tool" "$@"
    fi
}

if [[ -n "$PG_IMAGE" ]]; then
    USE_DOCKER=1
elif ! command -v pg_dump >/dev/null 2>&1 || ! command -v psql >/dev/null 2>&1; then
    USE_DOCKER=1
    PG_IMAGE="postgres:17-alpine"   # only used to ask the server its version
fi
if [[ "$USE_DOCKER" == "1" ]]; then
    command -v docker >/dev/null 2>&1 || fail "no pg_dump on PATH and no docker to run one"
fi

SERVER_NUM="$(pg_run psql "$DATABASE_URL" -XAtqc 'SHOW server_version_num')" \
    || fail "cannot connect to the database"
[[ "$SERVER_NUM" =~ ^[0-9]+$ ]] || fail "unexpected server_version_num '$SERVER_NUM'"
SERVER_MAJOR=$(( SERVER_NUM / 10000 ))
[[ "$SERVER_MAJOR" -ge 10 ]] || fail "unsupported server_version_num '$SERVER_NUM'"

if [[ "$USE_DOCKER" == "1" ]]; then
    # Same major as the server: a newer pg_dump emits settings an older
    # server rejects on restore (e.g. PG17's transaction_timeout).
    if [[ -z "${BACKUP_PG_IMAGE:-}" ]]; then PG_IMAGE="postgres:${SERVER_MAJOR}-alpine"; fi
else
    CLIENT_MAJOR="$(pg_dump --version | grep -oE '[0-9]+' | head -1)"
    if [[ "$CLIENT_MAJOR" -lt "$SERVER_MAJOR" ]]; then
        command -v docker >/dev/null 2>&1 \
            || fail "pg_dump $CLIENT_MAJOR is older than server $SERVER_MAJOR and docker is unavailable"
        USE_DOCKER=1; PG_IMAGE="postgres:${SERVER_MAJOR}-alpine"
    fi
fi
if [[ "$USE_DOCKER" == "1" ]]; then DUMPER="docker $PG_IMAGE"; else DUMPER="$(command -v pg_dump)"; fi
log "server major $SERVER_MAJOR; dumping with $DUMPER"

# ── Dump ─────────────────────────────────────────────────────────────
log "dumping → $FINAL"
pg_run pg_dump "$DATABASE_URL" --no-owner --no-acl --format=plain | gzip -6 > "$PARTIAL"

# ── Verify ───────────────────────────────────────────────────────────
gzip -t "$PARTIAL" || fail "gzip integrity check failed"
SIZE="$(wc -c < "$PARTIAL" | tr -d ' ')"
[[ "$SIZE" -ge "$MIN_BYTES" ]] || fail "dump is only $SIZE bytes (< BACKUP_MIN_BYTES=$MIN_BYTES)"
gzip -dc "$PARTIAL" | tail -n 5 | grep -q 'PostgreSQL database dump complete' \
    || fail "dump trailer missing (pg_dump did not finish)"
mv -f "$PARTIAL" "$FINAL"
( cd "$BACKUP_DIR" && sha256sum "$NAME" > "$NAME.sha256" )
log "dump ok: $SIZE bytes"

# ── Upload ───────────────────────────────────────────────────────────
if [[ "$LOCAL_ONLY" != "1" ]]; then
    KEY="$S3_PREFIX/$NAME"
    SSE=(--sse AES256)
    if [[ -n "${BACKUP_S3_SSE_KMS_KEY:-}" ]]; then SSE=(--sse aws:kms --sse-kms-key-id "$BACKUP_S3_SSE_KMS_KEY"); fi
    log "uploading → s3://$S3_BUCKET/$KEY"
    aws s3 cp --only-show-errors "${SSE[@]}" --storage-class "$STORAGE_CLASS" "$FINAL" "s3://$S3_BUCKET/$KEY"
    aws s3 cp --only-show-errors "${SSE[@]}" "$FINAL.sha256" "s3://$S3_BUCKET/$KEY.sha256"
    REMOTE_SIZE="$(aws s3api head-object --bucket "$S3_BUCKET" --key "$KEY" --query ContentLength --output text)"
    [[ "$REMOTE_SIZE" == "$SIZE" ]] || fail "S3 object size $REMOTE_SIZE != local $SIZE"
    log "upload verified ($REMOTE_SIZE bytes)"

    if [[ "${BACKUP_S3_PRUNE:-0}" == "1" && -n "${BACKUP_S3_RETAIN_DAYS:-}" ]]; then
        [[ "$BACKUP_S3_RETAIN_DAYS" =~ ^[0-9]+$ && "$BACKUP_S3_RETAIN_DAYS" -ge 1 ]] \
            || fail "BACKUP_S3_RETAIN_DAYS must be a positive integer"
        CUTOFF="$(date -u -d "-$BACKUP_S3_RETAIN_DAYS days" +%Y-%m-%dT%H:%M:%SZ)"
        log "pruning S3 dumps older than $CUTOFF"
        aws s3api list-objects-v2 --bucket "$S3_BUCKET" --prefix "$S3_PREFIX/squadcode_" \
            --query "Contents[?LastModified<'$CUTOFF'].Key" --output text \
          | tr '\t' '\n' | { grep -E '/squadcode_[0-9TZ]+\.sql\.gz(\.sha256)?$' || true; } \
          | while read -r old; do
                aws s3 rm --only-show-errors "s3://$S3_BUCKET/$old"
            done
    fi
fi

# ── Local retention ──────────────────────────────────────────────────
find "$BACKUP_DIR" -maxdepth 1 -type f \( -name 'squadcode_*.sql.gz' -o -name 'squadcode_*.sql.gz.sha256' \) \
    -mtime "+$RETAIN_DAYS" -delete

if [[ -n "$HEARTBEAT" ]]; then curl -fsS -m 10 --retry 3 "$HEARTBEAT" >/dev/null 2>&1 || log "heartbeat ping failed (backup itself OK)"; fi
log "backup complete: $NAME"
