#!/bin/sh
# Minimal POSIX-sh collector for Diun script notifications (DIUN_NOTIF_SCRIPT_CMD).
# Appends deduplicated JSONL entries to DIUN_PENDING_FILE instead of sending
# one notification per image update.

set -eu

OUT_FILE="${DIUN_PENDING_FILE:-/data/pending-updates.jsonl}"
LOCK_FILE="${DIUN_PENDING_LOCK:-/data/.pending.lock}"
EXCLUDE_PATTERN="${DIUN_EXCLUDE_PATTERN:-}"

IMAGE="${DIUN_ENTRY_IMAGE:-}"
STATUS="${DIUN_ENTRY_STATUS:-update}"
DIGEST="${DIUN_ENTRY_DIGEST:-}"
CREATED="${DIUN_ENTRY_CREATED:-}"
HUBLINK="${DIUN_ENTRY_HUBLINK:-}"
TS="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"

[ -n "$IMAGE" ] || exit 0

# Optional comma-separated literal substring exclusion list.
if [ -n "$EXCLUDE_PATTERN" ]; then
    if printf '%s\n' "$EXCLUDE_PATTERN" | tr ',' '\n' | awk -v img="$IMAGE" '
        {
            gsub(/^[ \t]+|[ \t]+$/, "", $0)
            if (length($0) > 0 && index(img, $0) > 0) { found = 1; exit }
        }
        END { exit(found ? 0 : 1) }
    '; then
        exit 0
    fi
fi

json_escape() {
    # Character-by-character POSIX awk escaping works identically on GNU awk,
    # mawk, and Alpine BusyBox awk (where gsub(/\\/, "\\\\") drops a backslash).
    printf '%s' "$1" | awk '
        BEGIN { ORS="" }
        {
            out = ""
            n = length($0)
            for (i = 1; i <= n; i++) {
                c = substr($0, i, 1)
                if (c == "\\") out = out "\\\\"
                else if (c == "\"") out = out "\\\""
                else if (c == "\t") out = out "\\t"
                else if (c == "\r") out = out "\\r"
                else if (c >= " ") out = out c
            }
            if (NR > 1) printf "\\n"
            printf "%s", out
        }'
}

RAW_KEY="${IMAGE}|${DIGEST}"
E_KEY="$(json_escape "$RAW_KEY")"
E_IMAGE="$(json_escape "$IMAGE")"
E_STATUS="$(json_escape "$STATUS")"
E_DIGEST="$(json_escape "$DIGEST")"
E_CREATED="$(json_escape "$CREATED")"
E_HUBLINK="$(json_escape "$HUBLINK")"

mkdir -p "$(dirname "$OUT_FILE")"

(
    flock -x 9 || exit 1
    touch "$OUT_FILE"
    if [ -n "$DIGEST" ]; then
        if NEEDLE="\"key\":\"${E_KEY}\"" awk 'index($0, ENVIRON["NEEDLE"]) > 0 { found = 1; exit } END { exit(found ? 0 : 1) }' "$OUT_FILE"; then
            exit 0
        fi
    fi
    printf '{"ts":"%s","key":"%s","image":"%s","status":"%s","digest":"%s","created":"%s","hublink":"%s"}\n' \
        "$TS" "$E_KEY" "$E_IMAGE" "$E_STATUS" "$E_DIGEST" "$E_CREATED" "$E_HUBLINK" >> "$OUT_FILE"
    chmod 600 "$OUT_FILE" 2>/dev/null || true
) 9>"$LOCK_FILE"
