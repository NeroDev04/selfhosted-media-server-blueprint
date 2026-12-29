#!/bin/bash
set -euo pipefail

# ==============================================================================
# Isolated Test & Syntax Validation Runner
# Never touches live containers, host services, media mounts, or real .env files.
# ==============================================================================

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

echo "==> [1/3] Shell syntax checks..."
for sh_file in \
    scripts/require_mount_entrypoint.sh \
    scripts/diun_collect.sh \
    scripts/arr_post_import_hook.sh; do
    sh -n "$sh_file"
done

for bash_file in \
    scripts/backup_configs.sh \
    scripts/restore_from_backup.sh \
    scripts/docker_maintenance.sh \
    scripts/setup_host.sh \
    scripts/run_tests.sh \
    tests/installer_clean_host_e2e.sh \
    tests/update_stack_e2e.sh \
    templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example; do
    bash -n "$bash_file"
done
echo "    Shell syntax OK."

echo "==> [2/3] Python compilation checks..."
python3 -m py_compile \
    scripts/bootstrap_stack.py \
    scripts/container_update_report.py \
    scripts/host_maintenance.py \
    scripts/install.py \
    scripts/cpu_thermal_limit.py \
    scripts/healthcheck.py \
    scripts/jellyfin_config.py \
    scripts/media_audit.py \
    scripts/media_integrity_guard.py \
    scripts/media_sync.py \
    scripts/recyclarr_presets.py \
    scripts/sab_integrity_hook.py \
    scripts/season_quarantine.py \
    scripts/setup_wizard.py \
    scripts/update_stack.py \
    scripts/web_panel.py \
    scripts/toolkit/*.py \
    tests/*.py
echo "    Python syntax OK."

echo "==> [3/3] Isolated unit, integration, and Compose validation tests..."
REQUIRE_OPTIONAL_TEST_DEPS="${REQUIRE_OPTIONAL_TEST_DEPS:-0}"
test_log=""
cleanup_test_log() {
    if [ -n "$test_log" ]; then
        rm -f "$test_log"
    fi
}
trap cleanup_test_log EXIT

if [ "$REQUIRE_OPTIONAL_TEST_DEPS" = "1" ]; then
    echo "    Verifying required CI test dependencies (Pillow, ffmpeg, ffprobe)..."
    python3 -c '
import sys
sys.path.insert(0, "scripts")
from toolkit.sync_banners import banners_available
import PIL
assert banners_available(), "Pillow is required when REQUIRE_OPTIONAL_TEST_DEPS=1"
print(f"    Python: {sys.executable} ({sys.version.split()[0]}) | Pillow: {PIL.__version__}")
'
    for bin_name in ffmpeg ffprobe; do
        if ! command -v "$bin_name" >/dev/null 2>&1; then
            echo "ERROR: Missing required CI test dependency '$bin_name' on PATH (REQUIRE_OPTIONAL_TEST_DEPS=1)." >&2
            exit 1
        fi
        printf '    %s: %s (%s)\n' "$bin_name" "$(command -v "$bin_name")" "$("$bin_name" -version | head -n 1)"
    done
    test_log="$(mktemp)"
    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p "test_*.py" -v 2>&1 | tee "$test_log"
    if grep -qE '^OK \(skipped=[0-9]+\)' "$test_log" || grep -qE '\.\.\. skipped ' "$test_log"; then
        echo "ERROR: REQUIRE_OPTIONAL_TEST_DEPS=1 forbids skipped tests, but skips were reported:" >&2
        grep -E '\.\.\. skipped |^OK \(skipped=' "$test_log" >&2 || true
        exit 1
    fi
    if ! grep -qE '^OK$' "$test_log"; then
        echo "ERROR: Expected unittest summary 'OK' with zero skips." >&2
        exit 1
    fi
else
    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p "test_*.py" -v
fi
