#!/bin/bash
set -euo pipefail
umask 077

# ==============================================================================
# SQLite-Consistent Media Server Configuration Backup Script
#
# Safety defaults:
#   - Supports --dry-run (no archives, no mirror writes, no deletions).
#   - Excludes .env by default (opt in via BACKUP_INCLUDE_ENV=true; treat any
#     archive containing .env as a secret and store encrypted off-site).
#   - Uses Python sqlite3.Connection.backup + PRAGMA quick_check for WAL-safe
#     consistent database snapshots.
#   - Optional mirror copy enforces separate device + canary (fail-closed).
#   - Local and off-site pruning are DISABLED by default (opt-in only).
#   - Optional off-site sync via rclone is generic and disabled by default.
# ==============================================================================

SCRIPT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SOURCE_DIR="${SOURCE_DIR:-${SCRIPT_ROOT}}"
CONFIG_DIR="${CONFIG_DIR:-${SOURCE_DIR}/config}"
BACKUP_DIR="${BACKUP_DIR:-${SOURCE_DIR}/runtime/backups}"
DATA_DIR="${DATA_DIR:-}"
MEDIA_DIR="${MEDIA_DIR:-}"
MIRROR_DIR="${MIRROR_DIR:-}"
CANARY_NAME="${MOUNT_GUARD_CANARY_NAME:-.mount_ok}"
REQUIRE_SEPARATE_MIRROR_MOUNT="${REQUIRE_SEPARATE_MIRROR_MOUNT:-true}"
BACKUP_INCLUDE_ENV="${BACKUP_INCLUDE_ENV:-false}"
BACKUP_PRUNE_ENABLED="${BACKUP_PRUNE_ENABLED:-false}"
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-7}"
MIRROR_RETENTION_DAYS="${MIRROR_RETENTION_DAYS:-14}"
MIN_SQLITE_DBS="${MIN_SQLITE_DBS:-0}"
OFFSITE_RCLONE_REMOTE="${OFFSITE_RCLONE_REMOTE:-}"
OFFSITE_RCLONE_FOLDER="${OFFSITE_RCLONE_FOLDER:-mediaserver-backups}"
OFFSITE_PRUNE_ENABLED="${OFFSITE_PRUNE_ENABLED:-false}"
OFFSITE_RETENTION_DAYS="${OFFSITE_RETENTION_DAYS:-7}"
ARCHIVE_PREFIX="${ARCHIVE_PREFIX:-mediaserver_configs}"
DRY_RUN=false

usage() {
    cat <<EOF
Usage: ./scripts/backup_configs.sh [OPTIONS]

Options:
  --dry-run    Inspect configuration, compose file, and SQLite databases without
               creating archives, mirroring files, or pruning old backups.
  -h, --help   Show this help text.

Key environment variables (override defaults):
  SOURCE_DIR, CONFIG_DIR, BACKUP_DIR, MIRROR_DIR, MEDIA_DIR, DATA_DIR
  MIN_SQLITE_DBS (default: 0)
  BACKUP_INCLUDE_ENV (default: false)
  BACKUP_PRUNE_ENABLED (default: false)
  REQUIRE_SEPARATE_MIRROR_MOUNT (default: true)
  OFFSITE_RCLONE_REMOTE (default: empty/disabled)
  NOTIFY_WEBHOOK_URL, NOTIFY_FORMAT (default: empty/disabled, generic)
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run)
            DRY_RUN=true
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
    shift
done

TIMESTAMP="$(date -u +"%Y%m%d_%H%M%S")"
BACKUP_FILE="${BACKUP_DIR}/${ARCHIVE_PREFIX}_${TIMESTAMP}.tar.gz"
SNAPSHOT_STAGE=""

log() {
    echo "[$(date -u +"%Y-%m-%dT%H:%M:%SZ")] $*"
}

is_true() {
    case "${1:-}" in
        1|true|TRUE|yes|YES|on|ON) return 0 ;;
        *) return 1 ;;
    esac
}

send_failure_alert() {
    local exit_code="$1"
    local detail="${2:-Backup failed}"
    local webhook="${NOTIFY_WEBHOOK_URL:-}"
    local fmt="${NOTIFY_FORMAT:-generic}"
    local style="${DISCORD_CARD_STYLE:-modern}"
    if [ -z "$webhook" ]; then
        return 0
    fi
    PYTHONPATH="${SCRIPT_ROOT}/scripts${PYTHONPATH:+:${PYTHONPATH}}" \
        python3 - "$webhook" "$fmt" "$style" "$exit_code" "$detail" << 'PYEOF' >/dev/null 2>&1 || true
import sys
from toolkit.notify import WebhookNotifier

webhook, fmt, style, rc, detail = sys.argv[1:6]
WebhookNotifier(webhook, notify_format=fmt, source="backup_configs", card_style=style).send(
    "Media Server Backup Failed",
    [f"Exit code: {rc}", detail],
    severity="error",
)
PYEOF
}

on_exit() {
    local rc=$?
    if [ -n "${SNAPSHOT_STAGE:-}" ]; then
        rm -rf "$SNAPSHOT_STAGE"
    fi
    if [ "$rc" -ne 0 ] && [ "$DRY_RUN" = false ]; then
        send_failure_alert "$rc" "backup_configs.sh failed for configured SOURCE_DIR."
    fi
}
trap on_exit EXIT

log "Starting configuration backup (dry-run=${DRY_RUN})..."

if [ ! -f "${SOURCE_DIR}/docker-compose.yml" ]; then
    log "ERROR: docker-compose.yml not found in ${SOURCE_DIR}" >&2
    exit 1
fi

if [ "$DRY_RUN" = true ]; then
    if [ -d "$CONFIG_DIR" ]; then
        DB_COUNT="$(python3 - "$CONFIG_DIR" << 'PYEOF'
import os, sys
root_dir = sys.argv[1]
skip_dirs = {"metadata", "trickplay", "cache", "Cache", "logs", "log", "tailscale", "backups", "Backups"}
count = 0
for root, dirs, files in os.walk(root_dir):
    dirs[:] = [d for d in dirs if d not in skip_dirs]
    for name in files:
        if not name.endswith((".db", ".sqlite", ".sqlite3")):
            continue
        p = os.path.join(root, name)
        if os.path.islink(p):
            continue
        try:
            if os.path.getsize(p) > 0:
                with open(p, "rb") as fh:
                    if fh.read(16) == b"SQLite format 3\x00":
                        count += 1
        except OSError:
            continue
print(count)
PYEOF
)"
    else
        DB_COUNT="0"
    fi
    log "[DRY-RUN] Found ${DB_COUNT} SQLite database(s) under ${CONFIG_DIR} (MIN_SQLITE_DBS=${MIN_SQLITE_DBS})."
    if [ "$DB_COUNT" -lt "$MIN_SQLITE_DBS" ]; then
        log "[DRY-RUN] ERROR: Fewer SQLite databases than MIN_SQLITE_DBS=${MIN_SQLITE_DBS}." >&2
        exit 1
    fi
    log "[DRY-RUN] Would write archive to: ${BACKUP_FILE}"
    log "[DRY-RUN] Include .env: ${BACKUP_INCLUDE_ENV} | Mirror: ${MIRROR_DIR:-disabled} | Prune: ${BACKUP_PRUNE_ENABLED}"
    log "[DRY-RUN] Off-site rclone: ${OFFSITE_RCLONE_REMOTE:-disabled} | Off-site prune: ${OFFSITE_PRUNE_ENABLED}"
    exit 0
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
SNAPSHOT_STAGE="$(mktemp -d "${BACKUP_DIR}/.sqlite_stage_${TIMESTAMP}_XXXXXX")"

log "Creating consistent online SQLite snapshots..."
python3 - "$CONFIG_DIR" "$SNAPSHOT_STAGE" "$MIN_SQLITE_DBS" << 'PYEOF'
import os
import sqlite3
import sys

config_root = sys.argv[1]
stage_dir = sys.argv[2]
min_dbs = int(sys.argv[3])

SKIP_DIRS = {"metadata", "trickplay", "cache", "Cache", "logs", "log", "tailscale", "backups", "Backups"}
SKIP_FILES = {"logs.db"}

snap_root = os.path.join(stage_dir, "sqlite_snapshots")
os.makedirs(snap_root, exist_ok=True)

count = 0
errors = 0
if os.path.isdir(config_root):
    for root, dirs, files in os.walk(config_root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if name in SKIP_FILES or not name.endswith((".db", ".sqlite", ".sqlite3")):
                continue
            src_path = os.path.join(root, name)
            if os.path.islink(src_path) or os.path.getsize(src_path) == 0:
                continue
            with open(src_path, "rb") as fh:
                if fh.read(16) != b"SQLite format 3\x00":
                    continue
            rel_path = os.path.relpath(src_path, config_root)
            dst_path = os.path.join(snap_root, "config", rel_path)
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            src_conn = None
            dst_conn = None
            try:
                src_conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=15.0)
                dst_conn = sqlite3.connect(dst_path)
                with dst_conn:
                    src_conn.backup(dst_conn)
                qc = dst_conn.execute("PRAGMA quick_check").fetchone()
                if not qc or qc[0] != "ok":
                    raise RuntimeError(f"PRAGMA quick_check failed: {qc}")
                count += 1
            except Exception as exc:
                errors += 1
                print(f"[ERROR] Failed to snapshot config/{rel_path}: {exc}", file=sys.stderr)
                if os.path.exists(dst_path):
                    os.remove(dst_path)
            finally:
                if dst_conn is not None:
                    dst_conn.close()
                if src_conn is not None:
                    src_conn.close()

if errors > 0:
    print(f"[ERROR] {errors} SQLite snapshot(s) failed.", file=sys.stderr)
    sys.exit(1)
if count < min_dbs:
    print(f"[ERROR] Expected at least {min_dbs} SQLite database(s), snapshotted {count}.", file=sys.stderr)
    sys.exit(1)

print(f"Snapshotted {count} SQLite database(s) cleanly.")
PYEOF

ITEMS=("docker-compose.yml")
for optional_item in compose scripts host README.md; do
    if [ -e "${SOURCE_DIR}/${optional_item}" ]; then
        ITEMS+=("$optional_item")
    fi
done

if is_true "$BACKUP_INCLUDE_ENV" && [ -f "${SOURCE_DIR}/.env" ]; then
    log "WARN: BACKUP_INCLUDE_ENV=true - archive will contain secrets (.env). Store securely and encrypt off-site."
    ITEMS+=(".env")
fi

# Capture optional external DATA_DIR JSON state files
if [ -n "$DATA_DIR" ] && [ -d "$DATA_DIR" ]; then
    mkdir -p "${SNAPSHOT_STAGE}/data_states"
    find "$DATA_DIR" -maxdepth 1 -type f -name '*.json' -exec cp -p {} "${SNAPSHOT_STAGE}/data_states/" \;
fi

TMP_TAR="${SNAPSHOT_STAGE}/backup.tar"
COMMON_EXCLUDES=(
    --exclude="*/metadata*"
    --exclude="*/trickplay*"
    --exclude="*/cache*"
    --exclude="*/Cache*"
    --exclude="*/logs*"
    --exclude="*/log/*"
    --exclude="*.log*"
    --exclude="*.sock"
    --exclude="*transcode*"
    --exclude="tailscale"
    --exclude="*/tailscale*"
    --exclude="*/backups*"
    --exclude="*/Backups*"
    --exclude="*/__pycache__*"
    --exclude="*.pyc"
    --exclude="*.db"
    --exclude="*.db-wal"
    --exclude="*.db-shm"
    --exclude="*.db-journal"
    --exclude="*.sqlite"
    --exclude="*.sqlite-wal"
    --exclude="*.sqlite-shm"
    --exclude="*.sqlite3"
    --exclude="*.sqlite3-wal"
    --exclude="*.sqlite3-shm"
    --exclude="*.mkv"
    --exclude="*.mp4"
    --exclude="*.avi"
    --exclude="*.part"
)

TAR_RC=0
tar --warning=no-file-changed -cf "$TMP_TAR" \
    "${COMMON_EXCLUDES[@]}" \
    -C "$SOURCE_DIR" \
    "${ITEMS[@]}" || TAR_RC=$?

if [ "$TAR_RC" -gt 1 ]; then
    log "ERROR: tar creation failed with exit code ${TAR_RC}." >&2
    exit "$TAR_RC"
elif [ "$TAR_RC" -eq 1 ]; then
    log "WARN: Live file changed during archive creation (SQLite DBs snapshotted consistently)."
fi

# Append config directory separately (supports CONFIG_DIR outside SOURCE_DIR)
if [ -d "$CONFIG_DIR" ]; then
    CONFIG_PARENT="$(dirname "$CONFIG_DIR")"
    CONFIG_BASE="$(basename "$CONFIG_DIR")"
    CONFIG_TAR_RC=0
    tar --warning=no-file-changed \
        --transform="s,^${CONFIG_BASE},config," \
        "${COMMON_EXCLUDES[@]}" \
        -rf "$TMP_TAR" \
        -C "$CONFIG_PARENT" \
        "$CONFIG_BASE" || CONFIG_TAR_RC=$?
    if [ "$CONFIG_TAR_RC" -gt 1 ]; then
        log "ERROR: Failed archiving CONFIG_DIR (exit ${CONFIG_TAR_RC})." >&2
        exit "$CONFIG_TAR_RC"
    fi
fi

tar -rf "$TMP_TAR" -C "$SNAPSHOT_STAGE" sqlite_snapshots
if [ -d "${SNAPSHOT_STAGE}/data_states" ] && [ -n "$(ls -A "${SNAPSHOT_STAGE}/data_states" 2>/dev/null)" ]; then
    tar -rf "$TMP_TAR" -C "$SNAPSHOT_STAGE" data_states
fi

gzip -c "$TMP_TAR" > "${BACKUP_FILE}.tmp"
if [ ! -s "${BACKUP_FILE}.tmp" ] || ! gzip -t "${BACKUP_FILE}.tmp"; then
    log "ERROR: Compressed archive failed gzip integrity test." >&2
    rm -f "${BACKUP_FILE}.tmp"
    exit 1
fi
mv -f "${BACKUP_FILE}.tmp" "$BACKUP_FILE"
chmod 600 "$BACKUP_FILE"

python3 - "$BACKUP_FILE" "$MIN_SQLITE_DBS" << 'PYEOF'
import sys, tarfile
archive_path = sys.argv[1]
min_dbs = int(sys.argv[2])
with tarfile.open(archive_path, "r:gz") as tf:
    members = tf.getmembers()
names = {m.name for m in members if m.isfile()}
if "docker-compose.yml" not in names:
    raise SystemExit("[ERROR] docker-compose.yml missing from archive.")
snaps = [
    m for m in members
    if m.isfile()
    and m.name.startswith("sqlite_snapshots/")
    and m.name.endswith((".db", ".sqlite", ".sqlite3"))
    and m.size > 0
]
if len(snaps) < min_dbs:
    raise SystemExit(f"[ERROR] Expected >= {min_dbs} SQLite snapshots, found {len(snaps)}.")
print(f"Archive validated: docker-compose.yml + {len(snaps)} SQLite snapshot(s).")
PYEOF

log "Backup created: ${BACKUP_FILE}"

# Optional mirror copy (fail-closed mount & separate-device check)
if [ -n "$MIRROR_DIR" ]; then
    if is_true "$REQUIRE_SEPARATE_MIRROR_MOUNT"; then
        GUARD_BASE="${MEDIA_DIR:-$(dirname "$MIRROR_DIR")}"
        if [ ! -d "$GUARD_BASE" ] || [ ! -r "${GUARD_BASE}/${CANARY_NAME}" ]; then
            log "ERROR: Mirror mount canary missing (${GUARD_BASE}/${CANARY_NAME}). Refusing mirror write." >&2
            exit 1
        fi
        ROOT_DEV="$(stat -c '%d' /)"
        GUARD_DEV="$(stat -c '%d' "$GUARD_BASE")"
        if [ "$ROOT_DEV" = "$GUARD_DEV" ]; then
            log "ERROR: Mirror base (${GUARD_BASE}) shares device ID with /. Refusing mirror write." >&2
            exit 1
        fi
    fi
    mkdir -p "$MIRROR_DIR"
    chmod 700 "$MIRROR_DIR"
    MIRROR_FILE="${MIRROR_DIR}/$(basename "$BACKUP_FILE")"
    cp -p "$BACKUP_FILE" "${MIRROR_FILE}.tmp"
    chmod 600 "${MIRROR_FILE}.tmp"
    if [ ! -s "${MIRROR_FILE}.tmp" ] || ! gzip -t "${MIRROR_FILE}.tmp"; then
        log "ERROR: Mirror copy failed gzip integrity check." >&2
        rm -f "${MIRROR_FILE}.tmp"
        exit 1
    fi
    mv -f "${MIRROR_FILE}.tmp" "$MIRROR_FILE"
    chmod 600 "$MIRROR_FILE"
    log "Mirror backup created: ${MIRROR_FILE}"
fi

# Opt-in retention pruning (disabled by default)
if is_true "$BACKUP_PRUNE_ENABLED"; then
    log "Pruning local backups older than ${BACKUP_RETENTION_DAYS} days (explicitly enabled)..."
    find "$BACKUP_DIR" -maxdepth 1 -type f -name "${ARCHIVE_PREFIX}_*.tar.gz" -mtime +"$BACKUP_RETENTION_DAYS" -delete
    if [ -n "$MIRROR_DIR" ] && [ -d "$MIRROR_DIR" ]; then
        find "$MIRROR_DIR" -maxdepth 1 -type f -name "${ARCHIVE_PREFIX}_*.tar.gz" -mtime +"$MIRROR_RETENTION_DAYS" -delete
    fi
else
    log "INFO: Local backup pruning disabled (set BACKUP_PRUNE_ENABLED=true to enable)."
fi

# Optional generic off-site sync via rclone (disabled unless OFFSITE_RCLONE_REMOTE is set)
if [ -n "$OFFSITE_RCLONE_REMOTE" ]; then
    if ! command -v rclone >/dev/null 2>&1; then
        log "ERROR: OFFSITE_RCLONE_REMOTE is set, but rclone is not installed." >&2
        exit 1
    fi
    if ! rclone listremotes 2>/dev/null | grep -Fqx "${OFFSITE_RCLONE_REMOTE}:"; then
        log "ERROR: rclone remote '${OFFSITE_RCLONE_REMOTE}:' is not configured." >&2
        exit 1
    fi
    DEST="${OFFSITE_RCLONE_REMOTE}:${OFFSITE_RCLONE_FOLDER}"
    log "Copying backup to configured rclone remote (${DEST}/)..."
    rclone copy --transfers 1 --retries 3 --low-level-retries 5 "$BACKUP_FILE" "${DEST}/"
    if is_true "$OFFSITE_PRUNE_ENABLED"; then
        log "Pruning remote backups older than ${OFFSITE_RETENTION_DAYS} days (explicitly enabled)..."
        rclone delete "$DEST" --include "${ARCHIVE_PREFIX}_*.tar.gz" --min-age "${OFFSITE_RETENTION_DAYS}d"
    fi
    log "Off-site sync completed."
fi

log "Backup cycle completed."
