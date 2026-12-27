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
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p "test_*.py" -v
