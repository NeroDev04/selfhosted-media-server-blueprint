#!/bin/bash
set -euo pipefail

# ==============================================================================
# Isolated Real-Container E2E Test for scripts/update_stack.py (Roadmap #5)
#
# Uses ONLY a temporary directory, an ephemeral loopback-only local Docker
# registry (127.0.0.1), and tiny synthetic Python HTTP containers with a real
# SQLite database:
#   1. Dry-run preview: exit 0, zero .env writes, zero backups, zero pulls/restarts
#   2. Successful digest-pinned update (1.0.0 -> 1.1.0):
#        * Verified SQLite-consistent backup created (0600, excludes .env)
#        * Separate 0600 .env backup created
#        * Previous image (1.0.0) preserved locally
#        * Sibling container ('sidecar') ID completely unchanged (no recreate)
#        * Zero synthetic secret echoed
#   3. Intentional health-failure update (1.1.0 -> 1.2.0, /health -> HTTP 503):
#        * Exits non-zero (1), stops immediately (no queued follow-up updates)
#        * Previous image (1.1.0) preserved locally
#        * Sibling container ('sidecar') ID completely unchanged
#        * Concrete rollback instructions with immutable digest & DB caution
#        * Follow-up dry-run stays blocked until --ack-previous-failure
# ==============================================================================

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ISO="$(mktemp -d -t bp-update-e2e-XXXXXX)"
REG_NAME="bp-upd-reg-$$"
PROJECT="bp-upd-e2e-$$"
REG_PORT=""

cleanup() {
    local rc=$?
    if [ -f "${ISO}/docker-compose.yml" ] && [ -f "${ISO}/.env" ]; then
        COMPOSE_PROJECT_NAME="$PROJECT" docker compose \
            -f "${ISO}/docker-compose.yml" --env-file "${ISO}/.env" \
            down -v --remove-orphans >/dev/null 2>&1 || true
    fi
    docker stop "$REG_NAME" >/dev/null 2>&1 || true
    if [ -n "$REG_PORT" ]; then
        for tag in 1.0.0 1.1.0 1.2.0; do
            docker image rm "127.0.0.1:${REG_PORT}/bp-test-app:${tag}" >/dev/null 2>&1 || true
        done
        while IFS= read -r d_ref; do
            [ -n "$d_ref" ] && docker image rm "$d_ref" >/dev/null 2>&1 || true
        done < <(docker image ls --digests --format '{{.Repository}}@{{.Digest}}' "127.0.0.1:${REG_PORT}/bp-test-app" 2>/dev/null || true)
    fi
    rm -rf "$ISO"
    exit "$rc"
}
trap cleanup EXIT

echo "==> Starting ephemeral loopback-only registry..."
docker run -d --rm --name "$REG_NAME" -p 127.0.0.1::5000 registry:2 >/dev/null
REG_PORT="$(docker port "$REG_NAME" 5000/tcp | head -n 1 | awk -F: '{print $NF}')"
REPO_REF="127.0.0.1:${REG_PORT}/bp-test-app"
for _ in $(seq 1 30); do
    if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${REG_PORT}/v2/', timeout=2)" >/dev/null 2>&1; then
        break
    fi
    sleep 0.5
done

echo "==> Building & pushing synthetic 1.0.0 (healthy), 1.1.0 (healthy), 1.2.0 (unhealthy)..."
mkdir -p "${ISO}/build"
cat > "${ISO}/build/server.py" <<'PY'
import http.server, os
CODE = int(os.environ.get("HEALTH_CODE", "200"))
VER = os.environ.get("APP_VER", "1.0.0")
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(CODE)
        self.end_headers()
        self.wfile.write(f"ver={VER}\n".encode())
    def log_message(self, *args):
        pass
http.server.HTTPServer(("0.0.0.0", 8080), H).serve_forever()
PY
cat > "${ISO}/build/Dockerfile" <<'DOCKER'
FROM python:3.12.16-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc
ARG APP_VER=1.0.0
ARG HEALTH_CODE=200
ENV APP_VER=${APP_VER} HEALTH_CODE=${HEALTH_CODE}
COPY server.py /server.py
HEALTHCHECK --interval=1s --timeout=1s --retries=2 --start-period=1s \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=1)"
CMD ["python3", "/server.py"]
DOCKER

get_digest_ref() {
    local tag="$1"
    docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "${REPO_REF}:${tag}" \
        | grep "^${REPO_REF}@sha256:" | head -n 1 | awk -F@ '{print $2}'
}

docker build -q --build-arg APP_VER=1.0.0 --build-arg HEALTH_CODE=200 -t "${REPO_REF}:1.0.0" "${ISO}/build" >/dev/null
docker push -q "${REPO_REF}:1.0.0" >/dev/null
DIG_100="$(get_digest_ref 1.0.0)"

docker build -q --build-arg APP_VER=1.1.0 --build-arg HEALTH_CODE=200 -t "${REPO_REF}:1.1.0" "${ISO}/build" >/dev/null
docker push -q "${REPO_REF}:1.1.0" >/dev/null
DIG_110="$(get_digest_ref 1.1.0)"

docker build -q --build-arg APP_VER=1.2.0 --build-arg HEALTH_CODE=503 -t "${REPO_REF}:1.2.0" "${ISO}/build" >/dev/null
docker push -q "${REPO_REF}:1.2.0" >/dev/null
DIG_120="$(get_digest_ref 1.2.0)"

# Remove 1.1.0 and 1.2.0 locally so apply genuinely pulls from registry by digest!
IMG_100_ID="$(docker image inspect --format '{{.Id}}' "${REPO_REF}:1.0.0")"
docker image rm "${REPO_REF}:1.1.0" "${REPO_REF}:1.2.0" >/dev/null

echo "==> Preparing isolated Compose project, SQLite DB, and 0600 .env..."
mkdir -p "${ISO}/runtime/config/app" "${ISO}/runtime/data" "${ISO}/runtime/media" "${ISO}/runtime/backups" "${ISO}/scripts" "${ISO}/host/maintenance"
cp "${REPO_ROOT}/scripts/backup_configs.sh" "${ISO}/scripts/backup_configs.sh"
chmod +x "${ISO}/scripts/backup_configs.sh"
cp "${REPO_ROOT}/host/maintenance/container-policy.example.json" "${ISO}/host/maintenance/container-policy.example.json"
touch "${ISO}/runtime/data/.mount_ok" "${ISO}/runtime/media/.mount_ok"

python3 - "${ISO}/runtime/config/app/app.db" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
conn.execute("INSERT INTO items (label) VALUES ('synthetic-ok')")
conn.commit()
conn.close()
PY

cat > "${ISO}/docker-compose.yml" <<EOF
services:
  app:
    image: \${APP_IMAGE:-${REPO_REF}:1.0.0}
    restart: "no"
  sidecar:
    image: \${SIDECAR_IMAGE:-${REPO_REF}:1.0.0}
    restart: "no"
EOF

SYNTH_SECRET="UPD_E2E_SYNTH_SECRET_42"
cat > "${ISO}/.env" <<EOF
BIND_ADDRESS=127.0.0.1
MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false
CONFIG_DIR=./runtime/config
DATA_ROOT=./runtime/data
MEDIA_DIR=./runtime/media
BACKUP_DIR=./runtime/backups
JELLYFIN_API_KEY=${SYNTH_SECRET}
APP_IMAGE=${REPO_REF}:1.0.0@${DIG_100}
SIDECAR_IMAGE=${REPO_REF}:1.0.0@${DIG_100}
EOF
chmod 600 "${ISO}/.env"

export COMPOSE_PROJECT_NAME="$PROJECT"
docker compose -f "${ISO}/docker-compose.yml" --env-file "${ISO}/.env" up -d >/dev/null

REPO_ROOT="$REPO_ROOT" python3 - "${ISO}" "$REPO_REF" "$DIG_100" "$DIG_110" "$DIG_120" "$IMG_100_ID" "$SYNTH_SECRET" <<'PY'
import json, os, stat, subprocess, sys, time
from pathlib import Path

iso = Path(sys.argv[1])
repo, dig100, dig110, dig120, img100_id, secret = sys.argv[2:8]
env_file = iso / ".env"
state_file = iso / "runtime" / "installer-state.json"
backups = iso / "runtime" / "backups"
upd_script = Path(os.environ.get("REPO_ROOT", ".")) / "scripts" / "update_stack.py"

def ps_map():
    out = subprocess.check_output(
        ["docker", "compose", "-f", str(iso / "docker-compose.yml"), "--env-file", str(env_file), "ps", "--all", "--format", "json"],
        text=True,
    ).strip()
    rows = json.loads(out) if out.startswith("[") else [json.loads(l) for l in out.splitlines() if l.strip()]
    return {r["Service"]: r for r in rows}

# Wait until initial app + sidecar are healthy
for _ in range(30):
    pm = ps_map()
    if pm.get("app", {}).get("Health") == "healthy" and pm.get("sidecar", {}).get("Health") == "healthy":
        break
    time.sleep(0.5)
pm0 = ps_map()
assert pm0["app"]["Health"] == "healthy" and pm0["sidecar"]["Health"] == "healthy", pm0
sidecar_id_orig = pm0["sidecar"]["ID"]

# 1. Dry-run preview (zero mutations!)
orig_env_bytes = env_file.read_bytes()
target_110 = f"{repo}:1.1.0@{dig110}"
p1 = subprocess.run(
    [sys.executable, str(upd_script), "--project-dir", str(iso), "--services", "app", "--target", f"app={target_110}", "--json"],
    text=True, capture_output=True, check=False,
)
assert p1.returncode == 0, (p1.returncode, p1.stdout, p1.stderr)
assert secret not in p1.stdout and secret not in p1.stderr
plan1 = json.loads(p1.stdout)
assert plan1["ready_to_apply"] is True and plan1["dry_run"] is True, plan1
assert env_file.read_bytes() == orig_env_bytes
assert list(backups.glob("*.tar.gz")) == []
assert not (iso / "runtime" / "installer-state.json.update-journal.json").exists()
assert subprocess.run(["docker", "image", "inspect", target_110], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0
print("UPDATE_E2E_1_DRY_RUN_OK (0 mutations, 0 pulls)")

# 2. Confirmed apply 1.0.0 -> 1.1.0 (healthy!)
a1 = subprocess.run(
    [
        sys.executable, str(upd_script), "--project-dir", str(iso),
        "--services", "app", "--target", f"app={target_110}",
        "--apply", "--yes", "--confirm-plan", plan1["plan_sha256"],
        "--min-sqlite-dbs", "1", "--health-timeout", "30", "--json",
    ],
    text=True, capture_output=True, check=False,
)
assert a1.returncode == 0, (a1.returncode, a1.stdout, a1.stderr)
assert secret not in a1.stdout and secret not in a1.stderr
res1 = json.loads(a1.stdout)
assert res1["ok"] is True and res1["applied"] is True and res1["updated_services"] == ["app"], res1
assert res1["backup_sqlite_count"] >= 1
assert stat.S_IMODE(Path(res1["backup_archive"]).stat().st_mode) == 0o600
assert stat.S_IMODE(Path(res1["env_backup_path"]).stat().st_mode) == 0o600
assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
assert subprocess.run(["docker", "image", "inspect", img100_id], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
pm1 = ps_map()
assert pm1["sidecar"]["ID"] == sidecar_id_orig, "Sibling container 'sidecar' was recreated unexpectedly!"
assert pm1["app"]["Health"] == "healthy"
img110_id = subprocess.check_output(["docker", "image", "inspect", "--format", "{{.Id}}", target_110], text=True).strip()
print("UPDATE_E2E_2_HEALTHY_APPLY_OK (backup verified, prev image preserved, sidecar untouched)")

# 3. Intentional health-failure update 1.1.0 -> 1.2.0 (/health HTTP 503!)
target_120 = f"{repo}:1.2.0@{dig120}"
p2 = subprocess.run(
    [sys.executable, str(upd_script), "--project-dir", str(iso), "--services", "app", "--target", f"app={target_120}", "--json"],
    text=True, capture_output=True, check=False,
)
assert p2.returncode == 0, (p2.returncode, p2.stdout, p2.stderr)
plan2 = json.loads(p2.stdout)
assert plan2["ready_to_apply"] is True

a2 = subprocess.run(
    [
        sys.executable, str(upd_script), "--project-dir", str(iso),
        "--services", "app", "--target", f"app={target_120}",
        "--apply", "--yes", "--confirm-plan", plan2["plan_sha256"],
        "--min-sqlite-dbs", "1", "--health-timeout", "20", "--lang", "de", "--json",
    ],
    text=True, capture_output=True, check=False,
)
assert a2.returncode == 1, (a2.returncode, a2.stdout, a2.stderr)
assert secret not in a2.stdout and secret not in a2.stderr
res2 = json.loads(a2.stdout)
assert res2["status"] == "failed" and res2["failed_service"] == "app", res2
assert res2["previous_image_preserved"] is True
assert subprocess.run(["docker", "image", "inspect", img110_id], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
assert any(f"APP_IMAGE={repo}:1.1.0@{dig110}" in s for s in res2["rollback_steps"]), res2["rollback_steps"]
assert any("DB-MIGRATIONS-HINWEIS" in s for s in res2["rollback_steps"]), res2["rollback_steps"]
pm2 = ps_map()
assert pm2["sidecar"]["ID"] == sidecar_id_orig, "Sibling container 'sidecar' was recreated during failing update!"

# Follow-up dry-run must refuse until --ack-previous-failure
p3 = subprocess.run(
    [sys.executable, str(upd_script), "--project-dir", str(iso), "--services", "app", "--target", f"app={target_120}", "--json"],
    text=True, capture_output=True, check=False,
)
assert p3.returncode == 2, (p3.returncode, p3.stdout)
assert any("ack-previous-failure" in b for b in json.loads(p3.stdout)["blockers"])
print("UPDATE_E2E_3_HEALTH_FAILURE_ROLLBACK_OK (exit 1, prev 1.1.0 preserved, sidecar untouched, DE rollback + DB note)")
PY
