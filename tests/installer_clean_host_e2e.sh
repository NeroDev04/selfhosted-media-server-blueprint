#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Clean-Host CLI Installer E2E Test (BP90)
# Runs strictly inside fresh ephemeral CI runners (or an isolated disposable VM)
# using synthetic data and synthetic keys only. Never runs sudo/apt/reboot,
# never modifies repository .env, and never touches external providers/hosts.
# ==============================================================================

EXPECTED_ARCH=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --expected-arch)
            EXPECTED_ARCH="${2:-}"
            shift 2
            ;;
        *)
            echo "ERROR: Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

ROOT="${INSTALLER_E2E_ROOT:-/tmp/blueprint-e2e-installer}"
SEP_ROOT="${ROOT}-sep"
REC_ROOT="${ROOT}-rec"
ENV_FILE="$ROOT/.env"
STATE_FILE="$ROOT/state/installer-state.json"
SYNTH_JF_KEY="synthetic_bp90_jf_preserve_0001"
SYNTH_RADARR_KEY="synthetic_bp90_radarr_0002"
SYNTH_SONARR_KEY="synthetic_bp90_sonarr_0003"
SYNTH_SAB_KEY="synthetic_bp90_sab_0004"

# Track active compose flags for reliable teardown
CLEANUP_OVERLAYS=()
CLEANUP_PROFILES=()

cleanup() {
    set +e
    if [ -f "$ENV_FILE" ]; then
        local args=(compose --env-file "$ENV_FILE" -f "$REPO_ROOT/docker-compose.yml")
        local ov prof
        for ov in "${CLEANUP_OVERLAYS[@]}"; do
            args+=(-f "$REPO_ROOT/$ov")
        done
        for prof in "${CLEANUP_PROFILES[@]}"; do
            args+=(--profile "$prof")
        done
        docker "${args[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
    fi
    rm -rf "$ROOT" "$SEP_ROOT" "$REC_ROOT" /tmp/bp90_*.json
}
trap cleanup EXIT

wait_for_services_healthy() {
    local expected_csv="$1"
    shift
    local max_attempts="${1:-48}"
    shift
    local -a compose_cmd=("$@")
    local attempt status_out res
    for attempt in $(seq 1 "$max_attempts"); do
        status_out="$("${compose_cmd[@]}" ps --format json)"
        res="$(python3 -c '
import json, sys
raw = sys.argv[1].strip()
rows = json.loads(raw) if raw.startswith("[") else [json.loads(line) for line in raw.splitlines() if line.strip()]
expected = set(sys.argv[2].split(","))
by_name = {r.get("Service"): r.get("Health") or r.get("State") for r in rows}
extra = sorted(set(by_name) - expected)
missing = sorted(expected - set(by_name))
not_ok = {k: by_name[k] for k in sorted(expected & set(by_name)) if by_name[k] != "healthy"}
if not missing and not extra and not not_ok:
    print("ALL_HEALTHY")
else:
    print(f"WAITING missing={missing} extra={extra} states={not_ok}")
' "$status_out" "$expected_csv")"
        echo "  [${attempt}/${max_attempts}] ${res}"
        if [ "$res" = "ALL_HEALTHY" ]; then
            return 0
        fi
        if [ "$attempt" -eq "$max_attempts" ]; then
            "${compose_cmd[@]}" ps || true
            "${compose_cmd[@]}" logs --tail 40 || true
            return 1
        fi
        sleep 5
    done
}

wait_for_http_200() {
    local url="$1"
    local max_attempts="${2:-20}"
    local i code
    for i in $(seq 1 "$max_attempts"); do
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$url" || echo 000)"
        echo "  HTTP readiness ${url} [${i}/${max_attempts}]: ${code}"
        if [ "$code" = "200" ]; then
            return 0
        fi
        sleep 3
    done
    return 1
}

assert_loopback_only() {
    local -a compose_cmd=("$@")
    local status_out
    status_out="$("${compose_cmd[@]}" ps --format json)"
    python3 -c '
import json, sys
raw = sys.argv[1].strip()
rows = json.loads(raw) if raw.startswith("[") else [json.loads(line) for line in raw.splitlines() if line.strip()]
assert rows, "No running services found"
for r in rows:
    for pub in r.get("Publishers") or []:
        if pub.get("PublishedPort", 0) > 0:
            url = pub.get("URL", "")
            svc = r.get("Service")
            assert url == "127.0.0.1", f"Non-loopback binding on {svc}: {pub}"
print("PASS: loopback-only published ports verified")
' "$status_out"
}

assert_mode_600() {
    local path="$1"
    local mode
    mode="$(stat -c '%a' "$path")"
    if [ "$mode" != "600" ]; then
        echo "ERROR: Expected mode 600 on ${path}, got ${mode}" >&2
        exit 1
    fi
}

assert_no_secrets_in_file() {
    local path="$1"
    shift
    local secret
    for secret in "$@"; do
        if grep -Fq "$secret" "$path"; then
            echo "ERROR: Synthetic secret leaked into ${path}" >&2
            exit 1
        fi
    done
}

# Clean slate check
rm -rf "$ROOT" "$SEP_ROOT" "$REC_ROOT"

echo "=== [1/7] Verify CLI flags against install.py --help ==="
HELP_OUT="$(python3 scripts/install.py --help)"
for flag in --non-interactive --plan --apply --yes --allow-overwrite --start-stack \
    --resume --doctor --json --lang --env-output --state-file --config-dir \
    --data-root --media-dir --transcode-dir --backup-dir --profiles --overlays \
    --no-separate-device --separate-device --prepare-dirs --create-canary; do
    if ! grep -Fq -- "$flag" <<< "$HELP_OUT"; then
        echo "ERROR: Expected flag missing from install.py --help: ${flag}" >&2
        exit 1
    fi
done
echo "PASS: all documented installer CLI flags present in --help"

BASE_ARGS=(
    --non-interactive
    --env-output "$ENV_FILE"
    --state-file "$STATE_FILE"
    --config-dir "$ROOT/config"
    --data-root "$ROOT/data"
    --media-dir "$ROOT/media"
    --transcode-dir "$ROOT/transcode"
    --backup-dir "$ROOT/backups"
    --no-separate-device
    --prepare-dirs
    --create-canary
    --json
)

echo "=== [2/7] Preview (--plan) from empty root produces zero writes ==="
python3 scripts/install.py --plan "${BASE_ARGS[@]}" > /tmp/bp90_plan.json
python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["dry_run"] is True, d
assert d["applied"] is False, d
assert d["plan"]["profiles"] == [], d["plan"]["profiles"]
assert d["plan"]["overlays"] == [], d["plan"]["overlays"]
assert d["plan"]["validation"]["valid"] is True, d["plan"]["validation"]
assert len(d["plan"]["plan_sha256"]) == 64, d["plan"]["plan_sha256"]
print("PASS: preview valid (default Jellyfin-only, dry_run=true)")
' /tmp/bp90_plan.json
test ! -e "$ROOT"
echo "PASS: zero files or directories created during --plan"

echo "=== [3/7] Safety refusal gates (--apply w/o --yes, --start-stack w/o --apply, separate-device) ==="
set +e
python3 scripts/install.py --apply "${BASE_ARGS[@]}" > /tmp/bp90_refuse_yes.json 2>&1
RC_NO_YES=$?
python3 scripts/install.py --start-stack "${BASE_ARGS[@]}" > /tmp/bp90_refuse_start.json 2>&1
RC_NO_APPLY=$?
set -e
test "$RC_NO_YES" -eq 2
test "$RC_NO_APPLY" -eq 2
test ! -e "$ROOT"
echo "PASS: --apply without --yes and --start-stack without --apply refused cleanly (zero writes)"

# Default --separate-device on a single-disk host must fail closed before creating fallback canaries or starting containers
set +e
python3 scripts/install.py \
    --non-interactive --apply --yes --start-stack \
    --env-output "$SEP_ROOT/.env" \
    --state-file "$SEP_ROOT/state/installer-state.json" \
    --config-dir "$SEP_ROOT/config" \
    --data-root "$SEP_ROOT/data" \
    --media-dir "$SEP_ROOT/media" \
    --transcode-dir "$SEP_ROOT/transcode" \
    --backup-dir "$SEP_ROOT/backups" \
    --separate-device --prepare-dirs --create-canary --json > /tmp/bp90_sep.json
RC_SEP=$?
set -e
test "$RC_SEP" -ne 0
test ! -e "$SEP_ROOT/media/.mount_ok"
test -z "$(docker ps -q)"
echo "PASS: default separate-device gate refused fallback canary and container start (exit=${RC_SEP})"

echo "=== [4/7] Plain --apply --yes (default Jellyfin-only, NO auto-start, 0600 files) ==="
python3 scripts/install.py --apply --yes "${BASE_ARGS[@]}" > /tmp/bp90_apply_plain.json
python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["applied"] is True, d
assert d["dry_run"] is False, d
assert d["start_result"]["started"] is False, d["start_result"]
assert d["start_result"]["reason"] == "not_requested", d["start_result"]
assert d["plan"]["profiles"] == [], d["plan"]["profiles"]
print("PASS: plain --apply --yes wrote config without starting containers")
' /tmp/bp90_apply_plain.json
assert_mode_600 "$ENV_FILE"
assert_mode_600 "$STATE_FILE"
assert_mode_600 "${STATE_FILE}.recovery.json"
grep -q '^BIND_ADDRESS=127.0.0.1$' "$ENV_FILE"
grep -q '^MEDIA_SYNC_DRY_RUN=true$' "$ENV_FILE"
grep -q '^MEDIA_SYNC_RETENTION_DELETE_ENABLED=false$' "$ENV_FILE"
test -f "$ROOT/data/.mount_ok"
test -f "$ROOT/media/.mount_ok"
test -z "$(docker ps -q)"

# Overwrite refusal without --allow-overwrite
set +e
python3 scripts/install.py --apply --yes "${BASE_ARGS[@]}" > /tmp/bp90_no_overwrite.json
RC_NO_OVR=$?
set -e
test "$RC_NO_OVR" -eq 1
echo "PASS: 0600 .env/state/recovery verified and overwrite refused without --allow-overwrite"

echo "=== [5/7] Explicit --start-stack (Jellyfin-only), HTTP/health, doctor, and idempotent re-run ==="
python3 scripts/install.py --apply --yes --allow-overwrite --start-stack "${BASE_ARGS[@]}" > /tmp/bp90_start_core.json
python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["applied"] is True, d
assert d["start_result"]["started"] is True, d["start_result"]
print("PASS: explicit --start-stack succeeded for default Jellyfin-only")
' /tmp/bp90_start_core.json

CORE_COMPOSE=(docker compose --env-file "$ENV_FILE" -f "$REPO_ROOT/docker-compose.yml")
wait_for_services_healthy "jellyfin" 48 "${CORE_COMPOSE[@]}"
assert_loopback_only "${CORE_COMPOSE[@]}"
wait_for_http_200 "http://127.0.0.1:8096/health" 20
if [ -n "$EXPECTED_ARCH" ]; then
    ./scripts/verify_ci_arch.sh --expected-arch "$EXPECTED_ARCH" --containers jellyfin
fi

# Doctor read-only check (JSON + EN + DE)
python3 scripts/install.py --doctor --env-output "$ENV_FILE" --state-file "$STATE_FILE" --json > /tmp/bp90_doctor_core.json
python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["read_only"] is True, d
assert d["install_state"] == "healthy", d
assert d["exit_code"] == 0, d
assert d["recovery"]["install_in_progress"] is False, d["recovery"]
print("PASS: doctor reports healthy (exit 0, zero false port conflicts)")
' /tmp/bp90_doctor_core.json
python3 scripts/install.py --doctor --env-output "$ENV_FILE" --state-file "$STATE_FILE" --lang de > /dev/null
python3 scripts/install.py --doctor --env-output "$ENV_FILE" --state-file "$STATE_FILE" --lang en > /dev/null

# Idempotent re-run preserves synthetic secret verbatim and backs up .env with 0600
sed -i "s/^JELLYFIN_API_KEY=.*/JELLYFIN_API_KEY=${SYNTH_JF_KEY}/" "$ENV_FILE"
chmod 600 "$ENV_FILE"
python3 scripts/install.py --apply --yes --allow-overwrite "${BASE_ARGS[@]}" > /tmp/bp90_rerun.json
assert_mode_600 "$ENV_FILE"
assert_mode_600 "$STATE_FILE"
grep -q "^JELLYFIN_API_KEY=${SYNTH_JF_KEY}$" "$ENV_FILE"
assert_no_secrets_in_file "$STATE_FILE" "$SYNTH_JF_KEY"
assert_no_secrets_in_file "${STATE_FILE}.recovery.json" "$SYNTH_JF_KEY"
assert_no_secrets_in_file /tmp/bp90_rerun.json "$SYNTH_JF_KEY"
BAK_PATH="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["backup_env_path"])' /tmp/bp90_rerun.json)"
test -f "$BAK_PATH"
assert_mode_600 "$BAK_PATH"
echo "PASS: idempotent re-run created 0600 backup and preserved synthetic secret verbatim (zero leaks)"

echo "=== [6/7] Isolated interrupted apply & --resume recovery verification ==="
REC_ARGS=(
    --non-interactive
    --env-output "$REC_ROOT/.env"
    --state-file "$REC_ROOT/state/installer-state.json"
    --config-dir "$REC_ROOT/config"
    --data-root "$REC_ROOT/data"
    --media-dir "$REC_ROOT/media"
    --transcode-dir "$REC_ROOT/transcode"
    --backup-dir "$REC_ROOT/backups"
    --no-separate-device
    --prepare-dirs
    --create-canary
    --json
)
python3 scripts/install.py --apply --yes "${REC_ARGS[@]}" > /tmp/bp90_rec_init.json
REC_PLAN_SHA="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["plan"]["plan_sha256"])' /tmp/bp90_rec_init.json)"
sed -i "s/^JELLYFIN_API_KEY=.*/JELLYFIN_API_KEY=${SYNTH_JF_KEY}/" "$REC_ROOT/.env"
chmod 600 "$REC_ROOT/.env"

# Simulate mid-apply crash at phase=env_written matching exact journal schema
python3 - "$REC_ROOT/.env" "$REC_ROOT/state/installer-state.json.recovery.json" "$REC_PLAN_SHA" <<'PY'
import hashlib, json, os, sys
env_p, rec_p, plan_sha = sys.argv[1:4]
env_sha = hashlib.sha256(open(env_p, "rb").read()).hexdigest()
journal = {
    "schema_version": "1.0.0",
    "install_in_progress": True,
    "phase": "env_written",
    "plan_sha256": plan_sha,
    "env_output": env_p,
    "env_sha256_before": "",
    "env_sha256_after": env_sha,
    "state_sha256_after": "",
    "backup_env_path": "",
    "completed_steps": ["lock_acquired", "env_written"],
    "pid": 999999,
    "started_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:01Z",
    "completed_at": None,
    "error": "simulated interruption",
}
with open(rec_p, "w", encoding="utf-8") as fh:
    json.dump(journal, fh, indent=2, sort_keys=True)
    fh.write("\n")
os.chmod(rec_p, 0o600)
PY

set +e
python3 scripts/install.py --doctor --env-output "$REC_ROOT/.env" --state-file "$REC_ROOT/state/installer-state.json" --json > /tmp/bp90_rec_doc.json
RC_REC_DOC=$?
python3 scripts/install.py --apply --yes --allow-overwrite "${REC_ARGS[@]}" > /tmp/bp90_rec_block.json
RC_REC_BLOCK=$?
python3 scripts/install.py --resume --apply --yes --allow-overwrite --profiles usenet "${REC_ARGS[@]}" > /tmp/bp90_rec_mismatch.json
RC_REC_MISMATCH=$?
set -e
test "$RC_REC_DOC" -eq 2
test "$RC_REC_BLOCK" -eq 1
test "$RC_REC_MISMATCH" -eq 1
python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["install_state"] == "incomplete", d
assert d["recovery"]["install_in_progress"] is True, d["recovery"]
assert any("--resume" in s for s in d["next_steps"]), d["next_steps"]
print("PASS: doctor detects incomplete recovery (exit 2) and guides --resume")
' /tmp/bp90_rec_doc.json

python3 scripts/install.py --resume --apply --yes --allow-overwrite "${REC_ARGS[@]}" > /tmp/bp90_rec_resumed.json
python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["applied"] is True, d
rec = json.load(open(sys.argv[2]))
assert rec["install_in_progress"] is False, rec
assert rec["phase"] == "completed", rec
print("PASS: matching --resume completed cleanly and cleared install_in_progress")
' /tmp/bp90_rec_resumed.json "$REC_ROOT/state/installer-state.json.recovery.json"
grep -q "^JELLYFIN_API_KEY=${SYNTH_JF_KEY}$" "$REC_ROOT/.env"
assert_no_secrets_in_file "$REC_ROOT/state/installer-state.json.recovery.json" "$SYNTH_JF_KEY"

echo "=== [7/7] Modular opt-in path (media-management,usenet,automation + integrity-hooks) ==="
# Stop core Jellyfin-only container first to prove clean modular start
"${CORE_COMPOSE[@]}" down -v --remove-orphans

# Seed synthetic keys in .env (zero real providers/indexers)
python3 - "$ENV_FILE" "$SYNTH_JF_KEY" "$SYNTH_RADARR_KEY" "$SYNTH_SONARR_KEY" "$SYNTH_SAB_KEY" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
repl = {
    "JELLYFIN_API_KEY": sys.argv[2],
    "RADARR_API_KEY": sys.argv[3],
    "SONARR_API_KEY": sys.argv[4],
    "SABNZBD_API_KEY": sys.argv[5],
}
lines = []
seen = set()
for line in p.read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        k = line.split("=", 1)[0]
        if k in repl:
            lines.append(f"{k}={repl[k]}")
            seen.add(k)
            continue
    lines.append(line)
for k, v in repl.items():
    if k not in seen:
        lines.append(f"{k}={v}")
p.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
chmod 600 "$ENV_FILE"

CLEANUP_OVERLAYS=(compose/integrity-hooks.yml)
CLEANUP_PROFILES=(media-management usenet automation)

python3 scripts/install.py \
    --apply --yes --allow-overwrite --start-stack \
    --profiles media-management,usenet,automation \
    --overlays integrity-hooks \
    "${BASE_ARGS[@]}" > /tmp/bp90_mod_start.json

python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["applied"] is True, d
assert d["start_result"]["started"] is True, d["start_result"]
assert sorted(d["plan"]["profiles"]) == ["automation", "media-management", "usenet"], d["plan"]["profiles"]
assert d["plan"]["overlays"] == ["integrity-hooks"], d["plan"]["overlays"]
print("PASS: modular install.py --apply --yes --start-stack succeeded")
' /tmp/bp90_mod_start.json

MOD_COMPOSE=(
    docker compose
    --env-file "$ENV_FILE"
    -f "$REPO_ROOT/docker-compose.yml"
    -f "$REPO_ROOT/compose/integrity-hooks.yml"
    --profile media-management
    --profile usenet
    --profile automation
)
EXPECTED_SVCS="jellyfin,radarr,sonarr,bazarr,sabnzbd,prowlarr,media-sync"
wait_for_services_healthy "$EXPECTED_SVCS" 60 "${MOD_COMPOSE[@]}"
assert_loopback_only "${MOD_COMPOSE[@]}"
if [ -n "$EXPECTED_ARCH" ]; then
    ./scripts/verify_ci_arch.sh --expected-arch "$EXPECTED_ARCH" --containers jellyfin radarr sonarr bazarr sabnzbd prowlarr media-sync
fi

# Verify integrity-hooks mounted and media-sync remains read-only + dry-run
docker exec sabnzbd test -f /scripts/sab_integrity_hook.py
docker exec radarr test -f /scripts/arr_post_import_hook.sh
docker exec sonarr test -f /scripts/arr_post_import_hook.sh
if docker exec media-sync sh -c 'touch /data/media/.bp90_should_fail 2>/dev/null'; then
    echo "ERROR: media-sync could write to read-only /data/media!" >&2
    exit 1
fi
docker exec media-sync python -u /app/media_sync.py --once --lock-file /tmp/bp90_once.lock > /tmp/bp90_ms.json
python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["dry_run"] is True, d
assert d["mount_ok"] is True, d
assert d["retention"] is None or d["retention"]["applied_deletions"] == [], d
print("PASS: modular media-sync remains dry_run=true with mount_ok=true")
' /tmp/bp90_ms.json

# Verify HTTP endpoints & read-only doctor (no false port conflicts, no leaked synthetic keys)
wait_for_http_200 "http://127.0.0.1:8096/health" 20
python3 scripts/healthcheck.py \
    --data-dir "$ROOT/data" \
    --media-dir "$ROOT/media" \
    --allow-same-device \
    --jellyfin-url http://127.0.0.1:8096 \
    --check-url http://127.0.0.1:7878/ping \
    --check-url http://127.0.0.1:8989/ping \
    --check-url http://127.0.0.1:6767/ \
    --check-url http://127.0.0.1:9696/ping \
    --check-url "http://127.0.0.1:8080/api?mode=version"

python3 scripts/install.py --doctor --env-output "$ENV_FILE" --state-file "$STATE_FILE" --json > /tmp/bp90_doctor_mod.json
python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["read_only"] is True, d
assert d["install_state"] == "healthy", d
assert d["exit_code"] == 0, d
assert d["profiles"] == ["automation", "media-management", "usenet"] or set(d["profiles"]) == {"automation", "media-management", "usenet"}, d["profiles"]
print("PASS: modular doctor reports healthy (exit 0)")
' /tmp/bp90_doctor_mod.json
assert_no_secrets_in_file /tmp/bp90_doctor_mod.json "$SYNTH_JF_KEY" "$SYNTH_RADARR_KEY" "$SYNTH_SONARR_KEY" "$SYNTH_SAB_KEY"
assert_no_secrets_in_file "$STATE_FILE" "$SYNTH_JF_KEY" "$SYNTH_RADARR_KEY" "$SYNTH_SONARR_KEY" "$SYNTH_SAB_KEY"

# Verify synthetic keys preserved verbatim inside .env
grep -q "^JELLYFIN_API_KEY=${SYNTH_JF_KEY}$" "$ENV_FILE"
grep -q "^RADARR_API_KEY=${SYNTH_RADARR_KEY}$" "$ENV_FILE"
grep -q "^SONARR_API_KEY=${SYNTH_SONARR_KEY}$" "$ENV_FILE"
grep -q "^SABNZBD_API_KEY=${SYNTH_SAB_KEY}$" "$ENV_FILE"
assert_mode_600 "$ENV_FILE"
assert_mode_600 "$STATE_FILE"
rm -f /tmp/bp90_*.json

echo "=== ALL BP90 CLEAN-HOST INSTALLER E2E CHECKS PASSED ==="
