#!/bin/bash
set -euo pipefail

# ==============================================================================
# Opt-In Host Preparation Helper (Defaults to Dry-Run)
#
# - NEVER modifies system files, cron, systemd, sysctl, udev, or modprobe
#   unless --apply AND the matching explicit opt-in flag are provided.
# - Rejects installing template files that still contain <PLACEHOLDER> tokens.
# - Does NOT touch mount canaries unless --create-canary is explicitly passed.
# ==============================================================================

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APPLY=false
INIT_DIRS=true
CREATE_CANARY=false
INSTALL_SYSCTL=false
INSTALL_UDEV=false
INSTALL_MODPROBE=false
INSTALL_SYSTEMD=false
INSTALL_CRON=false
PROFILES=""

CONFIG_DIR="${CONFIG_DIR:-${REPO_DIR}/runtime/config}"
DATA_ROOT="${DATA_ROOT:-${REPO_DIR}/runtime/data}"
MEDIA_DIR="${MEDIA_DIR:-${REPO_DIR}/runtime/media}"
TRANSCODE_DIR="${TRANSCODE_DIR:-${REPO_DIR}/runtime/transcode}"
BACKUP_DIR="${BACKUP_DIR:-${REPO_DIR}/runtime/backups}"
CANARY_NAME="${MOUNT_GUARD_CANARY_NAME:-.mount_ok}"

usage() {
    cat <<EOF
Usage: ./scripts/setup_host.sh [OPTIONS]

Default mode is --dry-run (prints actions without modifying the host).

Options:
  --dry-run            Preview planned actions only (default).
  --apply              Execute selected actions (requires root only for /etc installs).
  --no-dirs            Skip local directory creation.
  --profiles LIST      Comma-separated profiles to pre-create CONFIG_DIR/MEDIA_DIR/DATA_ROOT subdirs.
  --create-canary      Explicitly create DATA_ROOT/${CANARY_NAME} and MEDIA_DIR/${CANARY_NAME} (only after verifying mounts; refuses unmounted fallback when separate device is required!).
  --install-sysctl     Opt-in: copy host/sysctl/99-mediaserver.conf (if no placeholders remain).
  --install-udev       Opt-in: copy host/udev/70-usb-hdd-no-autosuspend.rules (if customized).
  --install-modprobe   Opt-in: copy host/modprobe/disable-powerclamp.conf (if customized).
  --install-systemd    Opt-in: copy customized *.service / *.timer files from host/systemd/.
  --install-cron       Opt-in: append uncommented entries from host/crontab.example (no placeholders).
  -h, --help           Show this help text.
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run) APPLY=false ;;
        --apply) APPLY=true ;;
        --no-dirs) INIT_DIRS=false ;;
        --profiles)
            shift
            [ "$#" -gt 0 ] || { echo "ERROR: --profiles requires a comma-separated list." >&2; exit 1; }
            PROFILES="$1"
            ;;
        --create-canary) CREATE_CANARY=true ;;
        --install-sysctl) INSTALL_SYSCTL=true ;;
        --install-udev) INSTALL_UDEV=true ;;
        --install-modprobe) INSTALL_MODPROBE=true ;;
        --install-systemd) INSTALL_SYSTEMD=true ;;
        --install-cron) INSTALL_CRON=true ;;
        -h|--help) usage; exit 0 ;;
        *)
            echo "ERROR: Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
    shift
done

TARGET_USER="${SUDO_USER:-$(id -un)}"
TARGET_UID="$(id -u "$TARGET_USER")"
TARGET_GID="$(id -g "$TARGET_USER")"

NEEDS_ROOT=false
if [ "$INSTALL_SYSCTL" = true ] || [ "$INSTALL_UDEV" = true ] || [ "$INSTALL_MODPROBE" = true ] || [ "$INSTALL_SYSTEMD" = true ]; then
    NEEDS_ROOT=true
fi

if [ "$APPLY" = true ] && [ "$NEEDS_ROOT" = true ] && [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: Selected system-level install flags require root (run with sudo)." >&2
    exit 1
fi

run_cmd() {
    if [ "$APPLY" = false ]; then
        echo "[DRY-RUN] $*"
    else
        "$@"
    fi
}

check_no_placeholders() {
    local file="$1"
    if grep -Eq '<[A-Z_]+>' "$file"; then
        echo "ERROR: Refusing to install ${file}; unresolved <PLACEHOLDER> tokens remain." >&2
        return 1
    fi
    return 0
}

echo "==> Host setup for ${REPO_DIR} (user=${TARGET_USER} ${TARGET_UID}:${TARGET_GID}, mode=$([ "$APPLY" = true ] && echo apply || echo dry-run))"

if [ "$INIT_DIRS" = true ]; then
    # Always pre-create DATA_ROOT/media so nested /data/media bind mounts work even when /data is :ro,rslave
    DIRS=("$CONFIG_DIR" "${CONFIG_DIR}/jellyfin" "$DATA_ROOT" "${DATA_ROOT}/media" "$MEDIA_DIR" "${MEDIA_DIR}/movies" "${MEDIA_DIR}/tv" "$TRANSCODE_DIR" "$BACKUP_DIR")
    if [ -n "$PROFILES" ]; then
        IFS=',' read -r -a _prof_list <<< "$PROFILES"
        for _raw_prof in "${_prof_list[@]}"; do
            _prof="$(printf '%s' "$_raw_prof" | tr -d '[:space:]')"
            case "$_prof" in
                media-management)
                    DIRS+=("${CONFIG_DIR}/radarr" "${CONFIG_DIR}/sonarr" "${CONFIG_DIR}/bazarr")
                    ;;
                usenet)
                    DIRS+=("${CONFIG_DIR}/sabnzbd" "${CONFIG_DIR}/prowlarr" "${DATA_ROOT}/usenet/incomplete" "${DATA_ROOT}/usenet/complete")
                    ;;
                requests)
                    DIRS+=("${CONFIG_DIR}/seerr")
                    ;;
                retention)
                    DIRS+=("${CONFIG_DIR}/maintainerr")
                    ;;
                quality-profiles)
                    DIRS+=("${CONFIG_DIR}/recyclarr")
                    ;;
                monitoring)
                    DIRS+=("${CONFIG_DIR}/beszel" "${CONFIG_DIR}/beszel_agent")
                    ;;
                updates)
                    DIRS+=("${CONFIG_DIR}/diun")
                    ;;
                remote-tailscale)
                    DIRS+=("${CONFIG_DIR}/tailscale")
                    ;;
                tools)
                    DIRS+=("${CONFIG_DIR}/code-server")
                    ;;
                proxy)
                    DIRS+=("${CONFIG_DIR}/caddy" "${CONFIG_DIR}/caddy/data" "${CONFIG_DIR}/caddy/config")
                    ;;
                automation|autoheal|remote-cloudflare|"")
                    ;;
                *)
                    echo "ERROR: Unknown profile '${_prof}'." >&2
                    exit 1
                    ;;
            esac
        done
    fi
    run_cmd mkdir -p "${DIRS[@]}"
    if [ "$CREATE_CANARY" = true ]; then
        # Read MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE safely from env or local .env (never source .env!)
        REQ_SEP="${MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE:-}"
        if [ -z "$REQ_SEP" ] && [ -f "${REPO_DIR}/.env" ] && [ ! -L "${REPO_DIR}/.env" ]; then
            REQ_SEP="$(grep -E '^\s*MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE\s*=' "${REPO_DIR}/.env" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]"'"'" || true)"
        fi
        REQ_SEP="$(printf '%s' "${REQ_SEP:-true}" | tr '[:upper:]' '[:lower:]')"
        DATA_REAL="$(readlink -f "$DATA_ROOT" 2>/dev/null || realpath -m "$DATA_ROOT" 2>/dev/null || printf '%s' "$DATA_ROOT")"
        MEDIA_REAL="$(readlink -f "$MEDIA_DIR" 2>/dev/null || realpath -m "$MEDIA_DIR" 2>/dev/null || printf '%s' "$MEDIA_DIR")"
        if [ -L "${DATA_ROOT}/${CANARY_NAME}" ] || [ -L "${MEDIA_DIR}/${CANARY_NAME}" ]; then
            echo "ERROR: Refusing to create mount canary at symlink path." >&2
            exit 1
        fi
        if [ "$REQ_SEP" != "0" ] && [ "$REQ_SEP" != "false" ] && [ "$REQ_SEP" != "no" ] && [ "$REQ_SEP" != "off" ]; then
            if [ "$APPLY" = true ]; then
                MEDIA_DEV="$(stat -c '%d' "$MEDIA_DIR" 2>/dev/null || echo '')"
                DATA_DEV="$(stat -c '%d' "$DATA_ROOT" 2>/dev/null || echo '')"
                ROOT_DEV="$(stat -c '%d' / 2>/dev/null || echo '')"
                if [ -z "$MEDIA_DEV" ] || [ -z "$DATA_DEV" ] || [ -z "$ROOT_DEV" ] || [ "$MEDIA_DEV" = "$ROOT_DEV" ] || [ "$MEDIA_DEV" = "$DATA_DEV" ]; then
                    echo "ERROR: Refusing --create-canary because MEDIA_DIR (${MEDIA_DIR}) is not on a separate mounted device from DATA_ROOT (${DATA_ROOT}) and /. Verify mounts first or set MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false for single-disk setups." >&2
                    exit 1
                fi
            else
                echo "[DRY-RUN] Would verify MEDIA_DIR (${MEDIA_DIR}) is on a separate device from DATA_ROOT (${DATA_ROOT}) and / before creating canaries."
            fi
        fi
        run_cmd touch "${DATA_ROOT}/${CANARY_NAME}"
        if [ "$MEDIA_REAL" != "$DATA_REAL" ]; then
            run_cmd touch "${MEDIA_DIR}/${CANARY_NAME}"
        fi
    else
        echo "INFO: Mount canary not created (use --create-canary only after verifying real mounts)."
    fi
fi

if [ "$INSTALL_SYSCTL" = true ]; then
    SRC="${REPO_DIR}/host/sysctl/99-mediaserver.conf"
    [ -f "$SRC" ] || { echo "ERROR: Copy 99-mediaserver.conf.example to 99-mediaserver.conf first." >&2; exit 1; }
    check_no_placeholders "$SRC"
    run_cmd install -D -m 0644 "$SRC" /etc/sysctl.d/99-mediaserver.conf
    run_cmd sysctl --system
fi

if [ "$INSTALL_UDEV" = true ]; then
    SRC="${REPO_DIR}/host/udev/70-usb-hdd-no-autosuspend.rules"
    [ -f "$SRC" ] || { echo "ERROR: Copy 70-usb-hdd-no-autosuspend.rules.example to .rules first." >&2; exit 1; }
    check_no_placeholders "$SRC"
    run_cmd install -D -m 0644 "$SRC" /etc/udev/rules.d/70-usb-hdd-no-autosuspend.rules
    run_cmd udevadm control --reload-rules
fi

if [ "$INSTALL_MODPROBE" = true ]; then
    SRC="${REPO_DIR}/host/modprobe/disable-powerclamp.conf"
    [ -f "$SRC" ] || { echo "ERROR: Copy disable-powerclamp.conf.example to .conf first." >&2; exit 1; }
    check_no_placeholders "$SRC"
    run_cmd install -D -m 0644 "$SRC" /etc/modprobe.d/disable-powerclamp.conf
fi

if [ "$INSTALL_SYSTEMD" = true ]; then
    FOUND=0
    for unit in "${REPO_DIR}"/host/systemd/*.service "${REPO_DIR}"/host/systemd/*.timer; do
        [ -f "$unit" ] || continue
        check_no_placeholders "$unit"
        run_cmd install -D -m 0644 "$unit" "/etc/systemd/system/$(basename "$unit")"
        FOUND=$((FOUND + 1))
    done
    if [ "$FOUND" -eq 0 ]; then
        echo "ERROR: No customized *.service or *.timer files found (copy from *.example first)." >&2
        exit 1
    fi
    run_cmd systemctl daemon-reload
    echo "INFO: Units installed without auto-enabling. Review and enable manually via systemctl."
fi

if [ "$INSTALL_CRON" = true ]; then
    CRON_FILE="${REPO_DIR}/host/crontab.example"
    if [ -f "${REPO_DIR}/host/crontab.local" ]; then
        CRON_FILE="${REPO_DIR}/host/crontab.local"
    fi
    check_no_placeholders "$CRON_FILE"
    ACTIVE_LINES="$(grep -vE '^\s*(#|$)' "$CRON_FILE" || true)"
    if [ -z "$ACTIVE_LINES" ]; then
        echo "INFO: No active (uncommented) cron lines found in ${CRON_FILE}."
    elif [ "$APPLY" = false ]; then
        echo "[DRY-RUN] Would append cron entries from ${CRON_FILE} for user ${TARGET_USER}:"
        echo "$ACTIVE_LINES"
    else
        EXISTING="$(crontab -u "$TARGET_USER" -l 2>/dev/null || true)"
        NEW_CRON="$EXISTING"
        while IFS= read -r line; do
            [ -z "$line" ] && continue
            if ! printf '%s\n' "$EXISTING" | grep -Fqx "$line"; then
                NEW_CRON="${NEW_CRON:+${NEW_CRON}$'\n'}${line}"
            fi
        done <<< "$ACTIVE_LINES"
        printf '%s\n' "$NEW_CRON" | crontab -u "$TARGET_USER" -
    fi
fi

DOCKER_GID_LIVE="$(stat -c '%g' /var/run/docker.sock 2>/dev/null || echo 'not-detected')"
echo ""
echo "Detected local IDs (review before copying into .env):"
echo "  PUID=${TARGET_UID}"
echo "  PGID=${TARGET_GID}"
echo "  DOCKER_GID=${DOCKER_GID_LIVE}"
if command -v getent >/dev/null 2>&1; then
    echo "  video group:  $(getent group video 2>/dev/null | cut -d: -f3 || echo 'not-found')"
    echo "  render group: $(getent group render 2>/dev/null | cut -d: -f3 || echo 'not-found')"
fi
echo ""
echo "Next steps:"
echo "  1. Copy .env.example to .env and chmod 600 .env"
echo "  2. Mount dedicated media storage (if used) and create canary files locally"
echo "  3. Validate config: docker compose config >/dev/null"
echo "  4. Start core service: docker compose up -d"
