#!/bin/sh
set -eu

# ==============================================================================
# Fail-Closed Mount & Canary Guard for Media Containers
# Verifies that MOUNT_GUARD_PATH exists, is readable with MOUNT_GUARD_CANARY,
# and (when MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true) resides on a different
# device than MOUNT_GUARD_PARENT and /.
# ==============================================================================

GUARD_ENABLED="${MOUNT_GUARD_ENABLED:-true}"
MEDIA_PATH="${MOUNT_GUARD_PATH:-/data/media}"
PARENT_PATH="${MOUNT_GUARD_PARENT:-/data}"
CANARY_PATH="${MOUNT_GUARD_CANARY:-${MEDIA_PATH}/.mount_ok}"
REQUIRE_SEPARATE="${MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE:-true}"

is_false() {
    case "${1:-}" in
        0|false|FALSE|no|NO|off|OFF) return 0 ;;
        *) return 1 ;;
    esac
}

check_mount() {
    if is_false "$GUARD_ENABLED"; then
        return 0
    fi
    if [ ! -d "$MEDIA_PATH" ] || [ ! -r "$CANARY_PATH" ]; then
        return 1
    fi
    if is_false "$REQUIRE_SEPARATE"; then
        return 0
    fi
    media_dev="$(stat -c '%d' "$MEDIA_PATH" 2>/dev/null || echo '')"
    parent_dev="$(stat -c '%d' "$PARENT_PATH" 2>/dev/null || echo '')"
    root_dev="$(stat -c '%d' / 2>/dev/null || echo '')"
    if [ -z "$media_dev" ] || [ -z "$root_dev" ]; then
        return 1
    fi
    if [ "$media_dev" = "$root_dev" ]; then
        return 1
    fi
    if [ -n "$parent_dev" ] && [ "$media_dev" = "$parent_dev" ]; then
        return 1
    fi
    return 0
}

if [ "${1:-}" = "--check" ]; then
    if ! check_mount; then
        echo "[mount-guard] ERROR: ${MEDIA_PATH} is not mounted or canary ${CANARY_PATH} is missing/unreadable." >&2
        exit 1
    fi
    exit 0
fi

if ! check_mount; then
    echo "[mount-guard] ERROR: ${MEDIA_PATH} is not mounted or canary ${CANARY_PATH} is missing/unreadable. Refusing start." >&2
    exit 1
fi

if [ "$#" -eq 0 ]; then
    echo "[mount-guard] ERROR: No command specified to exec." >&2
    exit 1
fi

exec "$@"
