#!/bin/sh
# Optional minimal POSIX CustomScript hook for Radarr & Sonarr (On Download / On Upgrade).
# Alpine-based Radarr/Sonarr images do not bundle Python; this hook immediately checks
# existence, non-zero size, copy size against the source file (when still present), and
# 4-byte EBML magic (1a45dfa3), then appends a JSONL event for optional follow-up by
# scripts/media_integrity_guard.py watch. Zero parser duplication, zero deletions.
set -u

EVENT_TYPE="${radarr_eventtype:-${sonarr_eventtype:-}}"
if [ "$EVENT_TYPE" = "Test" ]; then
    printf 'Integrity-PostImport OK (Test)\n'
    exit 0
fi

if [ -n "${radarr_moviefile_path:-}" ]; then
    APP="radarr"
    TARGET="${radarr_moviefile_path}"
    SOURCE="${radarr_moviefile_sourcepath:-}"
    DEFAULT_LOG="/config/logs/integrity_post_import.jsonl"
elif [ -n "${sonarr_episodefile_path:-}" ]; then
    APP="sonarr"
    TARGET="${sonarr_episodefile_path}"
    SOURCE="${sonarr_episodefile_sourcepath:-}"
    DEFAULT_LOG="/config/logs/integrity_post_import.jsonl"
else
    printf 'Integrity-PostImport WARN (unclear): no target path in environment\n'
    exit 0
fi

LOG_FILE="${MEDIA_POST_IMPORT_LOG:-$DEFAULT_LOG}"
LOG_DIR="$(dirname "$LOG_FILE")"
mkdir -p "$LOG_DIR" 2>/dev/null || true

TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
TARGET_SIZE=""
SOURCE_SIZE=""
MAGIC_OK="null"
STATUS="ok"
REASON=""
EXIT_CODE=0

json_escape() {
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr '\r\n\t' '   '
}

if [ ! -f "$TARGET" ]; then
    STATUS="truncated"
    REASON="target_missing"
    EXIT_CODE=1
else
    TARGET_SIZE="$(wc -c < "$TARGET" 2>/dev/null | tr -d ' ')"
    if [ -z "$TARGET_SIZE" ] || [ "$TARGET_SIZE" -eq 0 ] 2>/dev/null; then
        STATUS="truncated"
        REASON="target_empty"
        EXIT_CODE=1
    fi

    if [ -n "$SOURCE" ] && [ -f "$SOURCE" ]; then
        SOURCE_SIZE="$(wc -c < "$SOURCE" 2>/dev/null | tr -d ' ')"
        if [ -n "$SOURCE_SIZE" ] && [ -n "$TARGET_SIZE" ] && [ "$TARGET_SIZE" -lt "$SOURCE_SIZE" ] 2>/dev/null; then
            STATUS="truncated"
            REASON="copy_shorter_than_source(${TARGET_SIZE}<${SOURCE_SIZE})"
            EXIT_CODE=1
        fi
    fi

    case "$TARGET" in
        *.mkv|*.MKV|*.webm|*.WEBM|*.mka|*.MKA)
            MAGIC="$(od -An -tx1 -N4 "$TARGET" 2>/dev/null | tr -d ' \n')"
            if [ "$MAGIC" = "1a45dfa3" ]; then
                MAGIC_OK="true"
            else
                MAGIC_OK="false"
                if [ "$STATUS" = "ok" ]; then
                    STATUS="unclear"
                    REASON="non_ebml_magic(${MAGIC:-empty})"
                fi
            fi
            ;;
    esac
fi

[ -n "$TARGET_SIZE" ] || TARGET_SIZE="null"
[ -n "$SOURCE_SIZE" ] || SOURCE_SIZE="null"

ESC_TARGET="$(json_escape "$TARGET")"
ESC_SOURCE="$(json_escape "$SOURCE")"
ESC_EVENT="$(json_escape "$EVENT_TYPE")"
ESC_REASON="$(json_escape "$REASON")"

printf '{"ts":"%s","app":"%s","event_type":"%s","status":"%s","target":"%s","source":"%s","target_size":%s,"source_size":%s,"magic_ok":%s,"reason":"%s"}\n' \
    "$TS" "$APP" "$ESC_EVENT" "$STATUS" "$ESC_TARGET" "$ESC_SOURCE" "$TARGET_SIZE" "$SOURCE_SIZE" "$MAGIC_OK" "$ESC_REASON" \
    >> "$LOG_FILE" 2>/dev/null || true

if [ "$EXIT_CODE" -ne 0 ]; then
    printf 'Integrity-PostImport BLOCK (%s): %s [%s]\n' "$STATUS" "$TARGET" "$REASON"
else
    printf 'Integrity-PostImport %s: %s\n' "$STATUS" "$TARGET"
fi
exit "$EXIT_CODE"
