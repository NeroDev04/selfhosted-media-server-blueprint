#!/bin/bash
set -euo pipefail

# ==============================================================================
# Safe Docker Disk Audit & Opt-In Maintenance Script
#
# Defaults:
#   - DRY-RUN by default (requires explicit --apply to execute prune commands).
#   - Every prune category defaults to false (opt in via env vars).
#   - Never runs `docker image prune -a` (preserves inactive profile images).
# ==============================================================================

SCRIPT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT_DIR="${PROJECT_DIR:-${SCRIPT_ROOT}}"
MEDIA_DIR="${MEDIA_DIR:-}"
APPLY=false
SSD_WARN_PCT="${SSD_WARN_PCT:-85}"
PRUNE_UNTIL_CONTAINERS="${PRUNE_UNTIL_CONTAINERS:-24h}"
PRUNE_UNTIL_IMAGES="${PRUNE_UNTIL_IMAGES:-168h}"
PRUNE_UNTIL_BUILD_CACHE="${PRUNE_UNTIL_BUILD_CACHE:-168h}"
DOCKER_PRUNE_CONTAINERS="${DOCKER_PRUNE_CONTAINERS:-false}"
DOCKER_PRUNE_IMAGES="${DOCKER_PRUNE_IMAGES:-false}"
DOCKER_PRUNE_VOLUMES="${DOCKER_PRUNE_VOLUMES:-false}"
DOCKER_PRUNE_BUILD_CACHE="${DOCKER_PRUNE_BUILD_CACHE:-false}"
DOCKER_PRUNE_NETWORKS="${DOCKER_PRUNE_NETWORKS:-false}"
ERRORS=0

usage() {
    cat <<EOF
Usage: ./scripts/docker_maintenance.sh [OPTIONS]

Options:
  --dry-run    Audit disk space and show planned actions without modifying Docker (default).
  --apply      Execute explicitly enabled DOCKER_PRUNE_* actions.
  -h, --help   Show this help text.

Opt-in environment flags (all false by default):
  DOCKER_PRUNE_CONTAINERS=true   Prune stopped containers older than ${PRUNE_UNTIL_CONTAINERS}
  DOCKER_PRUNE_IMAGES=true       Prune dangling images older than ${PRUNE_UNTIL_IMAGES}
  DOCKER_PRUNE_VOLUMES=true      Prune unused anonymous volumes
  DOCKER_PRUNE_BUILD_CACHE=true  Prune build cache older than ${PRUNE_UNTIL_BUILD_CACHE}
  DOCKER_PRUNE_NETWORKS=true     Prune unused networks
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run) APPLY=false ;;
        --apply) APPLY=true ;;
        -h|--help) usage; exit 0 ;;
        *)
            echo "ERROR: Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
    shift
done

is_true() {
    case "${1:-}" in
        1|true|TRUE|yes|YES|on|ON) return 0 ;;
        *) return 1 ;;
    esac
}

log() {
    echo "[$(date -u +"%Y-%m-%dT%H:%M:%SZ")] $*"
}

send_failure_alert() {
    local rc="$1"
    local webhook="${NOTIFY_WEBHOOK_URL:-}"
    local fmt="${NOTIFY_FORMAT:-generic}"
    local style="${DISCORD_CARD_STYLE:-modern}"
    if [ -z "$webhook" ]; then
        return 0
    fi
    PYTHONPATH="${SCRIPT_ROOT}/scripts${PYTHONPATH:+:${PYTHONPATH}}" \
        python3 - "$webhook" "$fmt" "$style" "$rc" "$ERRORS" << 'PYEOF' >/dev/null 2>&1 || true
import sys
from toolkit.notify import WebhookNotifier

webhook, fmt, style, rc, errors = sys.argv[1:6]
WebhookNotifier(webhook, notify_format=fmt, source="docker_maintenance", card_style=style).send(
    "Docker Maintenance Failed",
    [f"Exit code: {rc}", f"Errors: {errors}"],
    severity="error",
)
PYEOF
}

on_exit() {
    local rc=$?
    if [ "$APPLY" = true ] && { [ "$rc" -ne 0 ] || [ "$ERRORS" -gt 0 ]; }; then
        send_failure_alert "$rc"
    fi
}
trap on_exit EXIT

log "Starting Docker maintenance (mode=$([ "$APPLY" = true ] && echo apply || echo dry-run))"

ROOT_USED="$(df -P / | awk 'NR==2 {print $5}' | tr -d '%')"
MEDIA_USED="N/A"
if [ -n "$MEDIA_DIR" ] && [ -d "$MEDIA_DIR" ]; then
    MEDIA_USED="$(df -P "$MEDIA_DIR" 2>/dev/null | awk 'NR==2 {print $5}' | tr -d '%' || echo "N/A")"
fi
log "Disk usage: root=/ ${ROOT_USED}% | media=${MEDIA_DIR:-unset} ${MEDIA_USED}%"
if [ -n "$ROOT_USED" ] && [ "$ROOT_USED" -ge "$SSD_WARN_PCT" ]; then
    log "WARN: Root filesystem usage is high (${ROOT_USED}% >= ${SSD_WARN_PCT}%)."
fi

run_step() {
    local label="$1"
    local flag="$2"
    shift 2
    if ! is_true "$flag"; then
        log "SKIP: ${label} (not opted in)"
        return 0
    fi
    if [ "$APPLY" = false ]; then
        log "[DRY-RUN] Would run: $*"
        return 0
    fi
    if ! command -v docker >/dev/null 2>&1; then
        log "ERROR: docker CLI not found for ${label}." >&2
        ERRORS=$((ERRORS + 1))
        return 0
    fi
    if "$@" >/dev/null 2>&1; then
        log "OK: ${label}"
    else
        log "ERROR: ${label} failed." >&2
        ERRORS=$((ERRORS + 1))
    fi
}

run_step "container prune" "$DOCKER_PRUNE_CONTAINERS" docker container prune -f --filter "until=${PRUNE_UNTIL_CONTAINERS}"
run_step "dangling image prune" "$DOCKER_PRUNE_IMAGES" docker image prune -f --filter "until=${PRUNE_UNTIL_IMAGES}"
run_step "anonymous volume prune" "$DOCKER_PRUNE_VOLUMES" docker volume prune -f
run_step "build cache prune" "$DOCKER_PRUNE_BUILD_CACHE" docker builder prune -f --filter "until=${PRUNE_UNTIL_BUILD_CACHE}"
run_step "unused network prune" "$DOCKER_PRUNE_NETWORKS" docker network prune -f

if [ "$ERRORS" -gt 0 ]; then
    log "Finished with ${ERRORS} error(s)." >&2
    exit 1
fi
log "Docker maintenance finished cleanly."
