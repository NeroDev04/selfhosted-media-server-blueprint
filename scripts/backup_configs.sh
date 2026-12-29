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
MIRROR_FILE=""
SNAPSHOT_STAGE=""
BACKUP_PHASE="preflight"

log() {
    echo "[$(date -u +"%Y-%m-%dT%H:%M:%SZ")] $*"
}

is_true() {
    case "${1:-}" in
        1|true|TRUE|yes|YES|on|ON) return 0 ;;
        *) return 1 ;;
    esac
}

is_positive_int() {
    [[ "${1:-}" =~ ^[1-9][0-9]*$ ]]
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
    if [ -n "${BACKUP_FILE:-}" ]; then
        rm -f "${BACKUP_FILE}.tmp"
    fi
    if [ -n "${MIRROR_FILE:-}" ]; then
        rm -f "${MIRROR_FILE}.tmp"
    fi
    if [ "$rc" -ne 0 ] && [ "$DRY_RUN" = false ]; then
        send_failure_alert "$rc" "backup_configs.sh failed during phase '${BACKUP_PHASE}'."
    fi
}
trap on_exit EXIT

log "Starting configuration backup (dry-run=${DRY_RUN})..."

strip_trailing_slashes() {
    local p="$1"
    while [ "$p" != "/" ] && [ "${p%/}" != "$p" ]; do
        p="${p%/}"
    done
    printf '%s' "$p"
}

BACKUP_DIR="$(strip_trailing_slashes "$BACKUP_DIR")"
CONFIG_DIR="$(strip_trailing_slashes "$CONFIG_DIR")"
if [ -n "$DATA_DIR" ]; then
    DATA_DIR="$(strip_trailing_slashes "$DATA_DIR")"
fi
if [ -n "$MIRROR_DIR" ]; then
    MIRROR_DIR="$(strip_trailing_slashes "$MIRROR_DIR")"
fi

if [ ! -f "${SOURCE_DIR}/docker-compose.yml" ]; then
    log "ERROR: docker-compose.yml not found in ${SOURCE_DIR}" >&2
    exit 1
fi
if [ -L "$BACKUP_DIR" ]; then
    log "ERROR: BACKUP_DIR is a symlink: ${BACKUP_DIR}. Refusing backup write." >&2
    exit 1
fi
if [ -L "$CONFIG_DIR" ]; then
    log "ERROR: CONFIG_DIR is a symlink: ${CONFIG_DIR}. Refusing backup." >&2
    exit 1
fi
if [ -n "$MIRROR_DIR" ] && [ -L "$MIRROR_DIR" ]; then
    log "ERROR: MIRROR_DIR is a symlink: ${MIRROR_DIR}. Refusing mirror write." >&2
    exit 1
fi
if ! [[ "${MIN_SQLITE_DBS:-0}" =~ ^[0-9]+$ ]]; then
    log "ERROR: MIN_SQLITE_DBS must be a non-negative integer (got '${MIN_SQLITE_DBS}')." >&2
    exit 1
fi
if is_true "$BACKUP_PRUNE_ENABLED"; then
    if ! is_positive_int "$BACKUP_RETENTION_DAYS"; then
        log "ERROR: BACKUP_RETENTION_DAYS must be a positive integer >= 1." >&2
        exit 1
    fi
    if [ -n "$MIRROR_DIR" ] && ! is_positive_int "$MIRROR_RETENTION_DAYS"; then
        log "ERROR: MIRROR_RETENTION_DAYS must be a positive integer >= 1." >&2
        exit 1
    fi
fi
if [ -n "$OFFSITE_RCLONE_REMOTE" ]; then
    if ! [[ "$OFFSITE_RCLONE_REMOTE" =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*$ ]]; then
        log "ERROR: Invalid OFFSITE_RCLONE_REMOTE name (use remote name without ':' or path characters)." >&2
        exit 1
    fi
    if [ -z "$OFFSITE_RCLONE_FOLDER" ] || [[ "$OFFSITE_RCLONE_FOLDER" == /* ]] || [[ "$OFFSITE_RCLONE_FOLDER" == */ ]] || [[ "$OFFSITE_RCLONE_FOLDER" == *\\* ]] || [[ "$OFFSITE_RCLONE_FOLDER" == *".."* ]] || [[ "$OFFSITE_RCLONE_FOLDER" =~ [[:cntrl:]] ]]; then
        log "ERROR: Invalid OFFSITE_RCLONE_FOLDER (must be a safe relative folder path)." >&2
        exit 1
    fi
    if is_true "$OFFSITE_PRUNE_ENABLED" && ! is_positive_int "$OFFSITE_RETENTION_DAYS"; then
        log "ERROR: OFFSITE_RETENTION_DAYS must be a positive integer >= 1." >&2
        exit 1
    fi
fi

if [ "$DRY_RUN" = true ]; then
    if [ -d "$CONFIG_DIR" ]; then
        DB_COUNT="$(python3 - "$CONFIG_DIR" << 'PYEOF'
import os, sys
root_dir = sys.argv[1]
# Intentionally do NOT exclude subtitles*, plugins/*_*, or maintainerr/ui*:
# user subtitles and installed plugin binaries are not guaranteed regenerable caches.
SKIP_DIRS = {"metadata", "trickplay", "MediaCover", "introskipper", "cache", "Cache", "logs", "log", "tailscale", "backups", "Backups"}
SKIP_FILES = {"logs.db"}
count = 0
for root, dirs, files in os.walk(root_dir):
    rel_dir = os.path.relpath(root, root_dir)
    rel_parts = () if rel_dir == "." else tuple(rel_dir.split(os.sep))
    def _skip_dir(d: str) -> bool:
        if d in SKIP_DIRS:
            return True
        sub = rel_parts + (d,)
        return (
            sub[:2] == ("recyclarr", "resources")
            or sub[:2] == ("bazarr", "backup")
            or (len(sub) >= 2 and sub[0] in ("sonarr", "radarr", "prowlarr") and sub[1].lower() == "backups")
        )
    dirs[:] = [d for d in dirs if not _skip_dir(d)]
    for name in files:
        if name in SKIP_FILES or not name.endswith((".db", ".sqlite", ".sqlite3")):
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
    if [ "$MIN_SQLITE_DBS" -eq 0 ] && [ "$DB_COUNT" -gt 0 ]; then
        log "[DRY-RUN] WARN: MIN_SQLITE_DBS=0 (recommended for production/migration backups: set MIN_SQLITE_DBS=${DB_COUNT} or higher so silent empty backups fail closed)."
    fi
    if [ "$DB_COUNT" -lt "$MIN_SQLITE_DBS" ]; then
        log "[DRY-RUN] ERROR: Fewer SQLite databases than MIN_SQLITE_DBS=${MIN_SQLITE_DBS}." >&2
        exit 1
    fi
    log "[DRY-RUN] Would write archive to: ${BACKUP_FILE}"
    log "[DRY-RUN] Include .env: ${BACKUP_INCLUDE_ENV} | Mirror: ${MIRROR_DIR:-disabled} | Prune: ${BACKUP_PRUNE_ENABLED}"
    log "[DRY-RUN] Off-site rclone: ${OFFSITE_RCLONE_REMOTE:-disabled} | Off-site prune: ${OFFSITE_PRUNE_ENABLED}"
    exit 0
fi

BACKUP_PHASE="sqlite_snapshot"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
SNAPSHOT_STAGE="$(mktemp -d "${BACKUP_DIR}/.sqlite_stage_${TIMESTAMP}_XXXXXX")"

log "Creating consistent online SQLite snapshots..."
python3 - "$CONFIG_DIR" "$SNAPSHOT_STAGE" "$MIN_SQLITE_DBS" << 'PYEOF'
import os
import sqlite3
import sys
from urllib.parse import quote

config_root = sys.argv[1]
stage_dir = sys.argv[2]
min_dbs = int(sys.argv[3])

# Intentionally do NOT exclude subtitles*, plugins/*_*, or maintainerr/ui*:
# user subtitles and installed plugin binaries are not guaranteed regenerable caches.
SKIP_DIRS = {"metadata", "trickplay", "MediaCover", "introskipper", "cache", "Cache", "logs", "log", "tailscale", "backups", "Backups"}
SKIP_FILES = {"logs.db"}

snap_root = os.path.join(stage_dir, "sqlite_snapshots")
os.makedirs(snap_root, exist_ok=True)

count = 0
errors = 0
if os.path.isdir(config_root):
    for root, dirs, files in os.walk(config_root):
        rel_dir = os.path.relpath(root, config_root)
        rel_parts = () if rel_dir == "." else tuple(rel_dir.split(os.sep))
        def _skip_dir(d: str) -> bool:
            if d in SKIP_DIRS:
                return True
            sub = rel_parts + (d,)
            return (
                sub[:2] == ("recyclarr", "resources")
                or sub[:2] == ("bazarr", "backup")
                or (len(sub) >= 2 and sub[0] in ("sonarr", "radarr", "prowlarr") and sub[1].lower() == "backups")
            )
        dirs[:] = [d for d in dirs if not _skip_dir(d)]
        for name in files:
            if name in SKIP_FILES or not name.endswith((".db", ".sqlite", ".sqlite3")):
                continue
            src_path = os.path.join(root, name)
            if os.path.islink(src_path):
                continue
            rel_path = os.path.relpath(src_path, config_root)
            try:
                if os.path.getsize(src_path) == 0:
                    continue
                with open(src_path, "rb") as fh:
                    if fh.read(16) != b"SQLite format 3\x00":
                        continue
            except OSError as exc:
                errors += 1
                print(f"[ERROR] Could not read config/{rel_path}: {exc}", file=sys.stderr)
                continue
            dst_path = os.path.join(snap_root, "config", rel_path)
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            src_conn = None
            dst_conn = None
            try:
                src_uri = f"file:{quote(os.path.abspath(src_path), safe='/')}?mode=ro"
                src_conn = sqlite3.connect(src_uri, uri=True, timeout=15.0)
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

if min_dbs == 0 and count > 0:
    print(f"[WARN] MIN_SQLITE_DBS=0 (recommended for production/migration backups: set MIN_SQLITE_DBS={count} or higher so silent empty backups fail closed).")
print(f"Snapshotted {count} SQLite database(s) cleanly.")
PYEOF

BACKUP_PHASE="tar_archive"
ITEMS=("docker-compose.yml")
for optional_item in compose scripts host README.md requirements-banners.txt; do
    if [ -e "${SOURCE_DIR}/${optional_item}" ]; then
        ITEMS+=("$optional_item")
    fi
done

if is_true "$BACKUP_INCLUDE_ENV" && [ -f "${SOURCE_DIR}/.env" ] && [ ! -L "${SOURCE_DIR}/.env" ]; then
    log "WARN: BACKUP_INCLUDE_ENV=true - archive will contain secrets (.env). Store securely and encrypt off-site."
    ITEMS+=(".env")
fi

# Capture optional external DATA_DIR JSON state files
if [ -n "$DATA_DIR" ] && [ -d "$DATA_DIR" ] && [ ! -L "$DATA_DIR" ]; then
    mkdir -p "${SNAPSHOT_STAGE}/data_states"
    find "$DATA_DIR" -maxdepth 1 -type f -name '*.json' -exec cp -p {} "${SNAPSHOT_STAGE}/data_states/" \;
fi

TMP_TAR="${SNAPSHOT_STAGE}/backup.tar"
COMMON_EXCLUDES=(
    --exclude="*/metadata*"
    --exclude="*/trickplay*"
    --exclude="*/MediaCover*"
    --exclude="*/introskipper*"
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

# Append config directory via Python tarfile (supports CONFIG_DIR outside SOURCE_DIR
# without fragile --transform regexes, skips symlinks/specials so restores stay valid).
if [ -d "$CONFIG_DIR" ]; then
    python3 - "$TMP_TAR" "$CONFIG_DIR" << 'PYEOF'
import os
import sys
import tarfile

tmp_tar, config_root = sys.argv[1], sys.argv[2]

# Intentionally do NOT exclude subtitles*, plugins/*_*, or maintainerr/ui*:
# user subtitles and installed plugin binaries are not guaranteed regenerable caches.
SKIP_DIRS = {
    "metadata", "trickplay", "MediaCover", "introskipper",
    "cache", "Cache", "logs", "log", "tailscale",
    "backups", "Backups", "__pycache__",
}
EXCLUDED_SUFFIXES = (
    ".sock", ".pyc",
    ".db", ".db-wal", ".db-shm", ".db-journal",
    ".sqlite", ".sqlite-wal", ".sqlite-shm",
    ".sqlite3", ".sqlite3-wal", ".sqlite3-shm",
    ".mkv", ".mp4", ".avi", ".part",
)

def _should_skip_dir(rel_parts: tuple[str, ...], d: str) -> bool:
    if d in SKIP_DIRS or "transcode" in d:
        return True
    if d.startswith(("metadata", "trickplay", "MediaCover", "introskipper", "cache", "Cache", "logs", "backups", "Backups", "__pycache__")):
        return True
    sub = rel_parts + (d,)
    if sub[:2] == ("recyclarr", "resources"):
        return True
    if sub[:2] == ("bazarr", "backup"):
        return True
    if len(sub) >= 2 and sub[0] in ("sonarr", "radarr", "prowlarr") and sub[1].lower() == "backups":
        return True
    return False

def _should_skip_file(name: str) -> bool:
    if name.endswith(".log") or ".log." in name or name.endswith(EXCLUDED_SUFFIXES) or "transcode" in name:
        return True
    return False

skipped_special = 0
with tarfile.open(tmp_tar, "a") as tf:
    root_info = tf.gettarinfo(config_root, arcname="config")
    root_info.mode = root_info.mode & 0o755
    tf.addfile(root_info)
    for root, dirs, files in os.walk(config_root, followlinks=False):
        rel_dir = os.path.relpath(root, config_root)
        rel_parts = () if rel_dir == "." else tuple(rel_dir.split(os.sep))
        kept_dirs = []
        for d in sorted(dirs):
            full_d = os.path.join(root, d)
            if os.path.islink(full_d):
                skipped_special += 1
                continue
            if _should_skip_dir(rel_parts, d):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for d in dirs:
            full_d = os.path.join(root, d)
            arc = "config/" + "/".join(rel_parts + (d,))
            info = tf.gettarinfo(full_d, arcname=arc)
            info.mode = info.mode & 0o755
            tf.addfile(info)
        for name in sorted(files):
            full_f = os.path.join(root, name)
            if os.path.islink(full_f):
                skipped_special += 1
                continue
            if _should_skip_file(name):
                continue
            try:
                info = tf.gettarinfo(full_f, arcname="config/" + "/".join(rel_parts + (name,)))
                if not info.isfile():
                    skipped_special += 1
                    continue
                info.mode = info.mode & 0o755
                with open(full_f, "rb") as fh:
                    tf.addfile(info, fh)
            except OSError as exc:
                print(f"[WARN] Skipped unreadable live file during config archive: {exc}", file=sys.stderr)

if skipped_special > 0:
    print(f"WARN: Skipped {skipped_special} symlink/special entry(ies) under CONFIG_DIR so archive stays restore-safe.")
PYEOF
fi

tar -rf "$TMP_TAR" -C "$SNAPSHOT_STAGE" sqlite_snapshots
if [ -d "${SNAPSHOT_STAGE}/data_states" ] && [ -n "$(ls -A "${SNAPSHOT_STAGE}/data_states" 2>/dev/null)" ]; then
    tar -rf "$TMP_TAR" -C "$SNAPSHOT_STAGE" data_states
fi

BACKUP_PHASE="archive_validation"
gzip -c "$TMP_TAR" > "${BACKUP_FILE}.tmp"
chmod 600 "${BACKUP_FILE}.tmp"
if [ ! -s "${BACKUP_FILE}.tmp" ] || ! gzip -t "${BACKUP_FILE}.tmp"; then
    log "ERROR: Compressed archive failed gzip integrity test." >&2
    rm -f "${BACKUP_FILE}.tmp"
    exit 1
fi

# Validate structure and restore-safety BEFORE committing .tmp into place.
python3 - "${BACKUP_FILE}.tmp" "$MIN_SQLITE_DBS" << 'PYEOF'
import posixpath
import sys
import tarfile

archive_path = sys.argv[1]
min_dbs = int(sys.argv[2])
with tarfile.open(archive_path, "r:gz") as tf:
    members = tf.getmembers()
names = set()
for m in members:
    name = m.name
    if not name or name.startswith("/") or "\\" in name:
        raise SystemExit(f"[ERROR] Unsafe path in created archive: {name!r}")
    norm = posixpath.normpath(name)
    if norm in (".", ""):
        continue
    if norm == ".." or norm.startswith("../") or "/../" in norm:
        raise SystemExit(f"[ERROR] Path traversal in created archive: {name!r}")
    if not (m.isfile() or m.isdir()):
        raise SystemExit(f"[ERROR] Disallowed symlink/hardlink/special entry in created archive: {name!r}")
    if m.isfile():
        names.add(norm)
if "docker-compose.yml" not in names:
    raise SystemExit("[ERROR] docker-compose.yml missing from archive.")
snaps = [
    m for m in members
    if m.isfile()
    and posixpath.normpath(m.name).startswith("sqlite_snapshots/")
    and posixpath.normpath(m.name).endswith((".db", ".sqlite", ".sqlite3"))
    and m.size > 0
]
if len(snaps) < min_dbs:
    raise SystemExit(f"[ERROR] Expected >= {min_dbs} SQLite snapshots, found {len(snaps)}.")
print(f"Archive validated: docker-compose.yml + {len(snaps)} SQLite snapshot(s) (restore-safe).")
PYEOF

mv -f "${BACKUP_FILE}.tmp" "$BACKUP_FILE"
chmod 600 "$BACKUP_FILE"
log "Backup created: ${BACKUP_FILE}"

# Optional mirror copy (fail-closed mount & separate-device check on both GUARD_BASE and MIRROR_DIR)
if [ -n "$MIRROR_DIR" ]; then
    BACKUP_PHASE="mirror_copy"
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
        MIRROR_CHECK_PATH="$MIRROR_DIR"
        while [ ! -e "$MIRROR_CHECK_PATH" ] && [ "$MIRROR_CHECK_PATH" != "/" ]; do
            MIRROR_CHECK_PATH="$(dirname "$MIRROR_CHECK_PATH")"
        done
        MIRROR_DEV="$(stat -c '%d' "$MIRROR_CHECK_PATH")"
        if [ "$ROOT_DEV" = "$MIRROR_DEV" ]; then
            log "ERROR: Mirror target (${MIRROR_CHECK_PATH}) shares device ID with /. Refusing mirror write." >&2
            exit 1
        fi
        if [ -d "$BACKUP_DIR" ]; then
            BACKUP_DEV="$(stat -c '%d' "$BACKUP_DIR")"
            if [ "$BACKUP_DEV" = "$MIRROR_DEV" ]; then
                log "ERROR: Mirror target (${MIRROR_CHECK_PATH}) shares device ID with BACKUP_DIR (${BACKUP_DIR}). Refusing mirror write." >&2
                exit 1
            fi
        fi
        if [ -d "$CONFIG_DIR" ]; then
            CONFIG_DEV="$(stat -c '%d' "$CONFIG_DIR")"
            if [ "$CONFIG_DEV" = "$MIRROR_DEV" ]; then
                log "ERROR: Mirror target (${MIRROR_CHECK_PATH}) shares device ID with CONFIG_DIR (${CONFIG_DIR}). Refusing mirror write." >&2
                exit 1
            fi
        fi
        if [ -z "$MEDIA_DIR" ] && [ -n "$DATA_DIR" ] && [ -d "$DATA_DIR" ]; then
            DATA_DEV="$(stat -c '%d' "$DATA_DIR")"
            if [ "$DATA_DEV" = "$MIRROR_DEV" ]; then
                log "ERROR: Mirror target (${MIRROR_CHECK_PATH}) shares device ID with DATA_DIR (${DATA_DIR}). Refusing mirror write." >&2
                exit 1
            fi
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
    MIRROR_FILE=""
    log "Mirror backup created under ${MIRROR_DIR}."
fi

# Opt-in retention pruning (disabled by default)
if is_true "$BACKUP_PRUNE_ENABLED"; then
    BACKUP_PHASE="retention_prune"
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
    BACKUP_PHASE="rclone_sync"
    if ! command -v rclone >/dev/null 2>&1; then
        log "ERROR: OFFSITE_RCLONE_REMOTE is set, but rclone is not installed." >&2
        exit 1
    fi
    RCLONE_REMOTES=""
    if ! RCLONE_REMOTES="$(rclone listremotes 2>/dev/null)"; then
        log "ERROR: rclone listremotes failed (unable to verify remote '${OFFSITE_RCLONE_REMOTE}:')." >&2
        exit 1
    fi
    if ! grep -Fqx -- "${OFFSITE_RCLONE_REMOTE}:" <<< "$RCLONE_REMOTES"; then
        log "ERROR: rclone remote '${OFFSITE_RCLONE_REMOTE}:' is not configured." >&2
        exit 1
    fi
    DEST="${OFFSITE_RCLONE_REMOTE}:${OFFSITE_RCLONE_FOLDER}"
    BASE_NAME="$(basename "$BACKUP_FILE")"
    log "Copying backup to configured rclone remote (${DEST}/)..."
    rclone copy --transfers 1 --retries 3 --low-level-retries 5 "$BACKUP_FILE" "${DEST}/"
    REMOTE_FOUND="$(rclone lsf --files-only "${DEST}/" --include "$BASE_NAME" 2>/dev/null || true)"
    if ! printf '%s\n' "$REMOTE_FOUND" | grep -Fqx "$BASE_NAME"; then
        log "ERROR: Off-site upload verification failed (${BASE_NAME} not found at ${DEST}/). Refusing remote pruning." >&2
        exit 1
    fi
    if is_true "$OFFSITE_PRUNE_ENABLED"; then
        log "Pruning remote backups older than ${OFFSITE_RETENTION_DAYS} days (explicitly enabled)..."
        rclone delete "$DEST" --include "${ARCHIVE_PREFIX}_*.tar.gz" --min-age "${OFFSITE_RETENTION_DAYS}d"
    fi
    log "Off-site sync completed."
fi

log "Backup cycle completed."
