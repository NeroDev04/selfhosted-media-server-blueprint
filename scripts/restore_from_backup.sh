#!/bin/bash
set -euo pipefail
umask 077

# ==============================================================================
# Verified Backup Restore Script (Fail-Closed, Tar-Slip & Symlink Safe)
#
# - Validates gzip integrity, archive member safety (rejects absolute paths,
#   parent traversal, symlinks, hardlinks, FIFOs, devices), compose file, and
#   every SQLite snapshot via PRAGMA quick_check before modifying anything.
# - Defaults to requiring explicit interactive confirmation (fails closed in
#   non-interactive environments unless --yes is passed).
# - Does NOT touch mount canaries unless --create-canary is explicitly passed.
# ==============================================================================

SCRIPT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_DIR="${TARGET_DIR:-${SCRIPT_ROOT}}"
CONFIG_DIR="${CONFIG_DIR:-${TARGET_DIR}/config}"
BACKUP_DIR="${BACKUP_DIR:-${TARGET_DIR}/runtime/backups}"
DATA_DIR="${DATA_DIR:-}"
CANARY_NAME="${MOUNT_GUARD_CANARY_NAME:-.mount_ok}"
ARCHIVE_PREFIX="${ARCHIVE_PREFIX:-mediaserver_configs}"
MIN_SQLITE_DBS="${MIN_SQLITE_DBS:-0}"
DRY_RUN=false
AUTO_YES=false
RESTORE_ENV=false
RESTORE_DATA_STATES=false
CREATE_CANARY=false
ARCHIVE=""

usage() {
    cat <<EOF
Usage: ./scripts/restore_from_backup.sh [OPTIONS] [PATH_TO_BACKUP.tar.gz]

Options:
  --dry-run              Extract to temp dir, validate archive safety and SQLite
                         snapshots, and show planned restore without changes.
  -y, --yes              Skip interactive confirmation prompt.
  --restore-env          Restore .env if present in the archive (chmod 600).
  --restore-data-states  Restore data_states/*.json into DATA_DIR (requires DATA_DIR).
  --create-canary        Explicitly create DATA_DIR/${CANARY_NAME} after restore.
  -h, --help             Show this help text.
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=true ;;
        -y|--yes) AUTO_YES=true ;;
        --restore-env) RESTORE_ENV=true ;;
        --restore-data-states) RESTORE_DATA_STATES=true ;;
        --create-canary) CREATE_CANARY=true ;;
        -h|--help) usage; exit 0 ;;
        -*)
            echo "ERROR: Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
        *)
            if [ -n "$ARCHIVE" ]; then
                echo "ERROR: Only one archive path may be provided." >&2
                exit 1
            fi
            ARCHIVE="$1"
            ;;
    esac
    shift
done

if [ -z "$ARCHIVE" ]; then
    ARCHIVE="$(ls -1t "${BACKUP_DIR}/${ARCHIVE_PREFIX}"_*.tar.gz 2>/dev/null | head -n 1 || true)"
    if [ -z "$ARCHIVE" ]; then
        echo "ERROR: No backup archive found under ${BACKUP_DIR}/${ARCHIVE_PREFIX}_*.tar.gz" >&2
        exit 1
    fi
fi

if [ ! -f "$ARCHIVE" ]; then
    echo "ERROR: Archive not found: $ARCHIVE" >&2
    exit 1
fi

RESTORE_TMP="$(mktemp -d "${TMPDIR:-/tmp}/mediaserver_restore_XXXXXX")"
cleanup() {
    rm -rf "$RESTORE_TMP"
}
trap cleanup EXIT

echo "==> Checking gzip integrity: $(basename "$ARCHIVE")"
gzip -t "$ARCHIVE"

echo "==> Validating archive entries and extracting safely to staging directory..."
python3 - "$ARCHIVE" "$RESTORE_TMP" "$MIN_SQLITE_DBS" << 'PYEOF'
import os
import posixpath
import shutil
import sys
import tarfile

archive_path, dest_root, min_dbs_raw = sys.argv[1], os.path.realpath(sys.argv[2]), int(sys.argv[3])

with tarfile.open(archive_path, "r:gz") as tf:
    members = tf.getmembers()
    safe_members = []
    file_names = set()
    for m in members:
        name = m.name
        if not name or name.startswith("/") or "\\" in name:
            raise SystemExit(f"ERROR: Unsafe path in archive: {name!r}")
        norm = posixpath.normpath(name)
        if norm in (".", ""):
            continue
        if norm == ".." or norm.startswith("../") or "/../" in norm:
            raise SystemExit(f"ERROR: Path traversal detected in archive: {name!r}")
        if not (m.isfile() or m.isdir()):
            raise SystemExit(f"ERROR: Disallowed archive entry type (symlink/hardlink/special): {name!r}")
        target = os.path.realpath(os.path.join(dest_root, norm))
        if target != dest_root and not target.startswith(dest_root + os.sep):
            raise SystemExit(f"ERROR: Extracted path escapes staging directory: {name!r}")
        safe_members.append((m, norm, target))
        if m.isfile():
            file_names.add(norm)

    if "docker-compose.yml" not in file_names:
        raise SystemExit("ERROR: docker-compose.yml missing from archive.")

    snaps = [
        m.name for m in members
        if m.isfile()
        and m.size > 0
        and posixpath.normpath(m.name).startswith("sqlite_snapshots/")
        and posixpath.normpath(m.name).endswith((".db", ".sqlite", ".sqlite3"))
    ]
    if len(snaps) < min_dbs_raw:
        raise SystemExit(f"ERROR: Expected >= {min_dbs_raw} SQLite snapshot(s), found {len(snaps)}.")

    for m, _norm, target in safe_members:
        if m.isdir():
            os.makedirs(target, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            src_fh = tf.extractfile(m)
            if src_fh is None:
                raise SystemExit(f"ERROR: Unable to read archive member: {m.name}")
            with src_fh, open(target, "wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
            os.chmod(target, 0o600 if os.path.basename(target) == ".env" else (m.mode & 0o755))

    print(f"Archive safe & extracted: {len(file_names)} file(s), {len(snaps)} SQLite snapshot(s), .env={'yes' if '.env' in file_names else 'no'}")
PYEOF

echo "==> Running PRAGMA quick_check on extracted SQLite snapshots..."
python3 - "$RESTORE_TMP/sqlite_snapshots" << 'PYEOF'
import os
import sqlite3
import sys

snap_root = sys.argv[1]
checked = 0
if os.path.isdir(snap_root):
    for root, _, files in os.walk(snap_root):
        for name in sorted(files):
            if not name.endswith((".db", ".sqlite", ".sqlite3")):
                continue
            path = os.path.join(root, name)
            rel = os.path.relpath(path, snap_root)
            if os.path.getsize(path) == 0:
                raise RuntimeError(f"{rel}: empty SQLite snapshot file")
            conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
            try:
                row = conn.execute("PRAGMA quick_check").fetchone()
                if not row or row[0] != "ok":
                    raise RuntimeError(f"{rel}: PRAGMA quick_check={row}")
                checked += 1
            finally:
                conn.close()
print(f"SQLite integrity OK: {checked}/{checked} database(s) passed PRAGMA quick_check.")
PYEOF

if [ -d "${RESTORE_TMP}/data_states" ]; then
    STATE_COUNT="$(find "${RESTORE_TMP}/data_states" -maxdepth 1 -type f -name '*.json' | wc -l | tr -d ' ')"
else
    STATE_COUNT="0"
fi

if [ "$DRY_RUN" = true ]; then
    echo ""
    echo "[DRY-RUN] No files were modified."
    echo "[DRY-RUN] Would restore into TARGET_DIR=${TARGET_DIR} (CONFIG_DIR=${CONFIG_DIR}):"
    for item in docker-compose.yml compose scripts host README.md config; do
        if [ -e "${RESTORE_TMP}/${item}" ]; then
            echo "  - ${item}"
        fi
    done
    if [ "$RESTORE_ENV" = true ] && [ -f "${RESTORE_TMP}/.env" ]; then
        echo "  - .env (chmod 600)"
    fi
    echo "  - sqlite_snapshots/* -> restored databases (removing stale -wal/-shm/-journal for restored files only)"
    if [ "$RESTORE_DATA_STATES" = true ]; then
        echo "  - data_states/*.json (${STATE_COUNT} file(s)) -> ${DATA_DIR:-UNSET}"
    fi
    exit 0
fi

if [ "$RESTORE_DATA_STATES" = true ] && [ -z "$DATA_DIR" ]; then
    echo "ERROR: --restore-data-states requires DATA_DIR to be set." >&2
    exit 1
fi

if [ "$CREATE_CANARY" = true ] && [ -z "$DATA_DIR" ]; then
    echo "ERROR: --create-canary requires DATA_DIR to be set." >&2
    exit 1
fi

if [ "$AUTO_YES" = false ]; then
    if [ ! -t 0 ]; then
        echo "ERROR: Non-interactive stdin without --yes; refusing destructive restore." >&2
        exit 1
    fi
    echo ""
    echo "WARNING: Existing configuration and matching SQLite databases in ${TARGET_DIR} will be overwritten."
    read -r -p "Continue? [y/N] " REPLY
    case "$REPLY" in
        y|Y|yes|YES) ;;
        *)
            echo "Aborted."
            exit 0
            ;;
    esac
fi

mkdir -p "$TARGET_DIR" "$CONFIG_DIR"
for item in docker-compose.yml compose scripts host README.md; do
    if [ -e "${RESTORE_TMP}/${item}" ]; then
        cp -a "${RESTORE_TMP}/${item}" "${TARGET_DIR}/"
    fi
done
if [ -d "${RESTORE_TMP}/config" ]; then
    cp -a "${RESTORE_TMP}/config/." "${CONFIG_DIR}/"
fi
if [ "$RESTORE_ENV" = true ] && [ -f "${RESTORE_TMP}/.env" ]; then
    cp -p "${RESTORE_TMP}/.env" "${TARGET_DIR}/.env"
    chmod 600 "${TARGET_DIR}/.env"
fi

echo "==> Restoring SQLite snapshots..."
python3 - "$RESTORE_TMP/sqlite_snapshots" "$TARGET_DIR" "$CONFIG_DIR" << 'PYEOF'
import os
import shutil
import sys

snap_root, target_dir, config_dir = sys.argv[1:4]
restored = 0
if os.path.isdir(snap_root):
    for root, _, files in os.walk(snap_root):
        for name in sorted(files):
            if name.endswith(("-wal", "-shm", "-journal")):
                continue
            src = os.path.join(root, name)
            rel = os.path.relpath(src, snap_root)
            if rel.startswith("config" + os.sep):
                dst = os.path.join(config_dir, rel[len("config" + os.sep):])
            else:
                dst = os.path.join(target_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            for suffix in ("-wal", "-shm", "-journal"):
                stale = dst + suffix
                if os.path.exists(stale):
                    os.remove(stale)
            shutil.copy2(src, dst)
            restored += 1
print(f"Restored {restored} SQLite database(s).")
PYEOF

if [ "$RESTORE_DATA_STATES" = true ] && [ "$STATE_COUNT" -gt 0 ]; then
    mkdir -p "$DATA_DIR"
    cp -p "${RESTORE_TMP}/data_states/"*.json "${DATA_DIR}/"
    chmod 600 "${DATA_DIR}/"*.json
fi

if [ "$CREATE_CANARY" = true ]; then
    mkdir -p "$DATA_DIR"
    touch "${DATA_DIR}/${CANARY_NAME}"
fi

echo "Restore completed. Review restored configuration and verify mount guards before starting containers."
