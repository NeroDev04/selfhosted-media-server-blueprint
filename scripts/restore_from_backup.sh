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
STOP_CONTAINERS=false
ARCHIVE=""

usage() {
    cat <<EOF
Usage: ./scripts/restore_from_backup.sh [OPTIONS] [PATH_TO_BACKUP.tar.gz]

Options:
  --dry-run              Extract to temp dir, validate archive safety and SQLite
                         snapshots, and show planned restore without changes.
  -y, --yes              Skip interactive confirmation prompt.
  --stop-containers      Explicitly run 'docker compose stop' for TARGET_DIR
                         before overwriting files if containers are running.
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
        --stop-containers) STOP_CONTAINERS=true ;;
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

check_safe_target_dir() {
    local label="$1"
    local path="$2"
    if [ -z "$path" ]; then
        echo "ERROR: ${label} must not be empty." >&2
        exit 1
    fi
    local norm="$path"
    while [ "$norm" != "/" ] && [ "${norm%/}" != "$norm" ]; do
        norm="${norm%/}"
    done
    if [ -L "$norm" ]; then
        echo "ERROR: ${label} is a symlink: ${norm}. Refusing restore target." >&2
        exit 1
    fi
    case "$norm" in
        /|/bin|/boot|/dev|/etc|/lib|/lib64|/proc|/root|/run|/sbin|/sys|/usr|/var)
            echo "ERROR: Refusing unsafe system directory for ${label}: ${norm}" >&2
            exit 1
            ;;
    esac
}

if ! [[ "${MIN_SQLITE_DBS:-0}" =~ ^[0-9]+$ ]]; then
    echo "ERROR: MIN_SQLITE_DBS must be a non-negative integer (got '${MIN_SQLITE_DBS}')." >&2
    exit 1
fi

check_safe_target_dir "TARGET_DIR" "$TARGET_DIR"
check_safe_target_dir "CONFIG_DIR" "$CONFIG_DIR"
while [ "$TARGET_DIR" != "/" ] && [ "${TARGET_DIR%/}" != "$TARGET_DIR" ]; do
    TARGET_DIR="${TARGET_DIR%/}"
done
while [ "$CONFIG_DIR" != "/" ] && [ "${CONFIG_DIR%/}" != "$CONFIG_DIR" ]; do
    CONFIG_DIR="${CONFIG_DIR%/}"
done
if [ -n "$DATA_DIR" ]; then
    check_safe_target_dir "DATA_DIR" "$DATA_DIR"
    while [ "$DATA_DIR" != "/" ] && [ "${DATA_DIR%/}" != "$DATA_DIR" ]; do
        DATA_DIR="${DATA_DIR%/}"
    done
fi

if [ -z "$ARCHIVE" ]; then
    while [ "$BACKUP_DIR" != "/" ] && [ "${BACKUP_DIR%/}" != "$BACKUP_DIR" ]; do
        BACKUP_DIR="${BACKUP_DIR%/}"
    done
    if [ -L "$BACKUP_DIR" ]; then
        echo "ERROR: BACKUP_DIR is a symlink: ${BACKUP_DIR}. Refusing auto-discovery." >&2
        exit 1
    fi
    ARCHIVE="$(ls -1t "${BACKUP_DIR}/${ARCHIVE_PREFIX}"_*.tar.gz 2>/dev/null | head -n 1 || true)"
    if [ -z "$ARCHIVE" ]; then
        echo "ERROR: No backup archive found under ${BACKUP_DIR}/${ARCHIVE_PREFIX}_*.tar.gz" >&2
        exit 1
    fi
fi

if [ -L "$ARCHIVE" ]; then
    echo "ERROR: Archive path is a symlink: ${ARCHIVE}. Refusing symlink archive." >&2
    exit 1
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
from urllib.parse import quote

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
            uri = f"file:{quote(os.path.abspath(path), safe='/')}?mode=ro&immutable=1"
            conn = sqlite3.connect(uri, uri=True)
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

COMPOSE_CHECK_RC=0
RUNNING_IDS=""
COMPOSE_ARGS=(compose --project-directory "$TARGET_DIR" -f "${TARGET_DIR}/docker-compose.yml")
if [ -f "${TARGET_DIR}/.env" ] && [ ! -L "${TARGET_DIR}/.env" ]; then
    COMPOSE_ARGS+=(--env-file "${TARGET_DIR}/.env")
fi
if [ -f "${TARGET_DIR}/docker-compose.yml" ] && [ ! -L "${TARGET_DIR}/docker-compose.yml" ] && command -v docker >/dev/null 2>&1; then
    RUNNING_IDS="$(docker "${COMPOSE_ARGS[@]}" ps -q 2>/dev/null)" || COMPOSE_CHECK_RC=$?
    if [ "$COMPOSE_CHECK_RC" -ne 0 ]; then
        RUNNING_IDS=""
        echo "INFO: Could not query running containers for TARGET_DIR (Docker unavailable or project inactive); ensure containers are stopped before applying."
    fi
fi

if [ "$DRY_RUN" = true ]; then
    echo ""
    if [ -n "$RUNNING_IDS" ]; then
        echo "[DRY-RUN] WARNING: Running container(s) detected for TARGET_DIR; stop them before applying restore (or pass --stop-containers)."
    fi
    echo "[DRY-RUN] No files were modified."
    echo "[DRY-RUN] Would restore into TARGET_DIR=${TARGET_DIR} (CONFIG_DIR=${CONFIG_DIR}):"
    for item in docker-compose.yml compose scripts host README.md requirements-banners.txt config; do
        if [ -e "${RESTORE_TMP}/${item}" ]; then
            echo "  - ${item}"
        fi
    done
    if [ -f "${RESTORE_TMP}/.env" ]; then
        if [ "$RESTORE_ENV" = true ]; then
            echo "  - .env (chmod 600)"
        else
            echo "  - .env (skipped; present in archive — pass --restore-env to restore)"
        fi
    fi
    echo "  - sqlite_snapshots/* -> restored databases (removing stale -wal/-shm/-journal for restored files only)"
    if [ "$RESTORE_DATA_STATES" = true ]; then
        echo "  - data_states/*.json (${STATE_COUNT} file(s)) -> ${DATA_DIR:-UNSET}"
        if [ -z "$DATA_DIR" ]; then
            echo "[DRY-RUN] WARNING: --restore-data-states requires DATA_DIR to be set when applying."
        fi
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
    if [ -n "$RUNNING_IDS" ] && [ "$STOP_CONTAINERS" = true ]; then
        echo "WARNING: Running containers in ${TARGET_DIR} will be stopped before restoring (--stop-containers)."
    fi
    read -r -p "Continue? [y/N] " REPLY
    case "$REPLY" in
        y|Y|yes|YES) ;;
        *)
            echo "Aborted."
            exit 0
            ;;
    esac
fi

if [ -n "$RUNNING_IDS" ]; then
    if [ "$STOP_CONTAINERS" = false ]; then
        echo "ERROR: Running container(s) detected for ${TARGET_DIR}. Refusing to overwrite live SQLite databases (stop stack first or pass --stop-containers)." >&2
        exit 1
    fi
    echo "==> Stopping running containers for ${TARGET_DIR} (--stop-containers)..."
    docker "${COMPOSE_ARGS[@]}" stop
    STILL_RUNNING="$(docker "${COMPOSE_ARGS[@]}" ps -q 2>/dev/null)" || {
        echo "ERROR: Could not re-verify containers stopped for ${TARGET_DIR}." >&2
        exit 1
    }
    if [ -n "$STILL_RUNNING" ]; then
        echo "ERROR: Container(s) still running for ${TARGET_DIR}; refusing restore." >&2
        exit 1
    fi
fi

echo "==> Applying validated restore safely (no-follow, atomic file replacement)..."
python3 - "$RESTORE_TMP" "$TARGET_DIR" "$CONFIG_DIR" "$DATA_DIR" "$CANARY_NAME" \
    "$RESTORE_ENV" "$RESTORE_DATA_STATES" "$CREATE_CANARY" << 'PYEOF'
import os
import shutil
import stat
import sys
import tempfile

(
    stage_root,
    target_dir,
    config_dir,
    data_dir,
    canary_name,
    restore_env_s,
    restore_states_s,
    create_canary_s,
) = sys.argv[1:9]

restore_env = restore_env_s == "true"
restore_states = restore_states_s == "true"
create_canary = create_canary_s == "true"

def check_root(label: str, path: str) -> None:
    if os.path.islink(path):
        raise SystemExit(f"ERROR: {label} is a symlink: {path}")
    if os.path.exists(path) and not os.path.isdir(path):
        raise SystemExit(f"ERROR: {label} exists and is not a directory: {path}")

def check_no_symlink_chain(root: str, rel: str, *, include_sidecars: bool = False) -> str:
    parts = [p for p in rel.split(os.sep) if p and p != "."]
    if any(p == ".." for p in parts):
        raise SystemExit(f"ERROR: Unsafe relative destination path: {rel!r}")
    cur = root
    for p in parts:
        cur = os.path.join(cur, p)
        if os.path.islink(cur):
            raise SystemExit(f"ERROR: Refusing to follow destination symlink: {cur}")
    if include_sidecars:
        for suffix in ("-wal", "-shm", "-journal"):
            side = cur + suffix
            if os.path.islink(side):
                raise SystemExit(f"ERROR: Refusing to touch symlinked SQLite sidecar: {side}")
    return cur

def collect_tree(src_root: str, dst_root: str, *, force_mode: int | None = None) -> list[tuple[str, str, int]]:
    ops: list[tuple[str, str, int]] = []
    if os.path.isfile(src_root):
        rel = os.path.basename(src_root)
        dst = check_no_symlink_chain(dst_root, rel)
        if os.path.isdir(dst):
            raise SystemExit(f"ERROR: Destination exists and is a directory: {dst}")
        mode = force_mode if force_mode is not None else (stat.S_IMODE(os.lstat(src_root).st_mode) & 0o755)
        ops.append((src_root, dst, mode))
        return ops
    for root, dirs, files in os.walk(src_root, followlinks=False):
        rel_dir = os.path.relpath(root, src_root)
        for d in sorted(dirs):
            rel_d = d if rel_dir == "." else os.path.join(rel_dir, d)
            dst_d = check_no_symlink_chain(dst_root, rel_d)
            if os.path.exists(dst_d) and not os.path.isdir(dst_d):
                raise SystemExit(f"ERROR: Destination exists and is not a directory: {dst_d}")
        for name in sorted(files):
            src_f = os.path.join(root, name)
            rel_f = name if rel_dir == "." else os.path.join(rel_dir, name)
            dst_f = check_no_symlink_chain(dst_root, rel_f)
            if os.path.isdir(dst_f):
                raise SystemExit(f"ERROR: Destination exists and is a directory: {dst_f}")
            mode = force_mode if force_mode is not None else (stat.S_IMODE(os.lstat(src_f).st_mode) & 0o755)
            ops.append((src_f, dst_f, mode))
    return ops

def atomic_copy(src: str, dst: str, mode: int) -> None:
    parent = os.path.dirname(dst)
    os.makedirs(parent, exist_ok=True)
    if os.path.islink(dst):
        raise SystemExit(f"ERROR: Refusing to overwrite symlink: {dst}")
    fd, tmp_path = tempfile.mkstemp(prefix=".restore_tmp_", dir=parent)
    try:
        with os.fdopen(fd, "wb") as dst_fh, open(src, "rb") as src_fh:
            shutil.copyfileobj(src_fh, dst_fh)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dst)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

# Phase 1: pre-validate ALL target paths before writing a single byte.
check_root("TARGET_DIR", target_dir)
check_root("CONFIG_DIR", config_dir)
if data_dir and (restore_states or create_canary):
    check_root("DATA_DIR", data_dir)

file_ops: list[tuple[str, str, int]] = []
for item in ("docker-compose.yml", "compose", "scripts", "host", "README.md", "requirements-banners.txt"):
    src_item = os.path.join(stage_root, item)
    if os.path.islink(src_item):
        raise SystemExit(f"ERROR: Refusing symlink in staging directory: {src_item}")
    if os.path.isdir(src_item):
        dst_item = check_no_symlink_chain(target_dir, item)
        if os.path.exists(dst_item) and not os.path.isdir(dst_item):
            raise SystemExit(f"ERROR: Destination exists and is not a directory: {dst_item}")
        file_ops.extend(collect_tree(src_item, dst_item))
    elif os.path.isfile(src_item):
        file_ops.extend(collect_tree(src_item, target_dir))

cfg_stage = os.path.join(stage_root, "config")
if os.path.isdir(cfg_stage):
    file_ops.extend(collect_tree(cfg_stage, config_dir))

env_stage = os.path.join(stage_root, ".env")
if restore_env and os.path.isfile(env_stage):
    dst_env = check_no_symlink_chain(target_dir, ".env")
    file_ops.append((env_stage, dst_env, 0o600))

sqlite_ops: list[tuple[str, str, int]] = []
snap_root = os.path.join(stage_root, "sqlite_snapshots")
if os.path.isdir(snap_root):
    for root, _, files in os.walk(snap_root, followlinks=False):
        for name in sorted(files):
            if name.endswith(("-wal", "-shm", "-journal")):
                continue
            src = os.path.join(root, name)
            rel = os.path.relpath(src, snap_root)
            if rel.startswith("config" + os.sep):
                base_root = config_dir
                sub_rel = rel[len("config" + os.sep):]
            else:
                base_root = target_dir
                sub_rel = rel
            dst = check_no_symlink_chain(base_root, sub_rel, include_sidecars=True)
            mode = stat.S_IMODE(os.lstat(src).st_mode) & 0o755
            sqlite_ops.append((src, dst, mode))

state_ops: list[tuple[str, str, int]] = []
states_dir = os.path.join(stage_root, "data_states")
if restore_states and os.path.isdir(states_dir):
    for name in sorted(os.listdir(states_dir)):
        if not name.endswith(".json"):
            continue
        src = os.path.join(states_dir, name)
        if not os.path.isfile(src) or os.path.islink(src):
            continue
        dst = check_no_symlink_chain(data_dir, name)
        state_ops.append((src, dst, 0o600))

canary_dst = ""
if create_canary:
    canary_dst = check_no_symlink_chain(data_dir, canary_name)

# Phase 2: apply atomically.
os.makedirs(target_dir, exist_ok=True)
os.makedirs(config_dir, exist_ok=True)
if data_dir and (state_ops or create_canary):
    os.makedirs(data_dir, exist_ok=True)

for src, dst, mode in file_ops:
    atomic_copy(src, dst, mode)

for src, dst, mode in sqlite_ops:
    for suffix in ("-wal", "-shm", "-journal"):
        stale = dst + suffix
        if os.path.exists(stale):
            os.remove(stale)
    atomic_copy(src, dst, mode)

for src, dst, mode in state_ops:
    atomic_copy(src, dst, mode)

if canary_dst:
    if os.path.islink(canary_dst):
        raise SystemExit(f"ERROR: Refusing to touch symlinked canary: {canary_dst}")
    open(canary_dst, "a", encoding="utf-8").close()

print(f"Restored {len(file_ops)} config/project file(s), {len(sqlite_ops)} SQLite database(s), {len(state_ops)} data state file(s).")
PYEOF

echo "Restore completed. Review restored configuration and verify mount guards before starting containers."
