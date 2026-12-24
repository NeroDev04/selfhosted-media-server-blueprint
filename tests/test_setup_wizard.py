"""Isolated synthetic tests for scripts/setup_wizard.py."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import setup_wizard  # noqa: E402


class SetupWizardTests(unittest.TestCase):
    def test_detect_host_environment_synthetic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            mem = t / "meminfo"
            mem.write_text("MemTotal:       16384000 kB\n", encoding="utf-8")
            dri = t / "dri"
            dri.mkdir()
            (dri / "renderD128").write_text("", encoding="utf-8")
            sock = t / "docker.sock"
            sock.write_text("", encoding="utf-8")
            info = setup_wizard.detect_host_environment(meminfo_path=mem, dri_path=dri, docker_sock=sock)
            self.assertEqual(info["mem_total_mib"], 16000)
            self.assertEqual(info["dri_devices"], ["renderD128"])
            self.assertTrue(info["docker_gid"].isdigit())

    def test_render_env_and_compose_command(self) -> None:
        tpl = "PUID=1000\nJELLYFIN_API_KEY=\nTIMEZONE=UTC\n"
        out = setup_wizard.render_env_content(tpl, {"PUID": "1001", "TIMEZONE": "Etc/UTC"})
        self.assertIn("PUID=1001", out)
        self.assertIn("JELLYFIN_API_KEY=\n", out)
        self.assertIn("TIMEZONE=Etc/UTC", out)
        cmd = setup_wizard.build_compose_command(["media-management", "automation"], "intel")
        self.assertIn("-f compose/gpu-intel.yml", cmd)
        self.assertIn("--profile media-management --profile automation up -d", cmd)
        urls = setup_wizard.build_internal_url_overrides(["media-management", "usenet", "automation", "requests", "retention"])
        self.assertEqual(urls["JELLYFIN_URL"], "http://jellyfin:8096")
        self.assertEqual(urls["RADARR_URL"], "http://radarr:7878")
        self.assertEqual(urls["SONARR_URL"], "http://sonarr:8989")
        self.assertEqual(urls["SABNZBD_URL"], "http://sabnzbd:8080")
        self.assertEqual(urls["SEERR_URL"], "http://seerr:5055")
        self.assertEqual(urls["MAINTAINERR_URL"], "http://maintainerr:6246")
        self.assertEqual(setup_wizard.build_internal_url_overrides(["monitoring"]), {})

    def test_hardware_tiers_gpu_and_storage_separation(self) -> None:
        self.assertEqual(setup_wizard.recommend_hardware_tier(None), "compact")
        self.assertEqual(setup_wizard.recommend_hardware_tier(4096), "compact")
        self.assertEqual(setup_wizard.recommend_hardware_tier(16384), "balanced")
        self.assertEqual(setup_wizard.recommend_hardware_tier(32768), "performance")
        compact = setup_wizard.recommend_service_limits("compact", 2)
        perf = setup_wizard.recommend_service_limits("performance", 8)
        self.assertEqual(compact["JELLYFIN_MEM_LIMIT"], "1536m")
        self.assertEqual(perf["JELLYFIN_MEM_LIMIT"], "4096m")
        self.assertEqual(perf["CADDY_MEM_LIMIT"], "256m")
        self.assertEqual(setup_wizard.recommend_gpu_overlay([], False), "none")
        self.assertEqual(setup_wizard.recommend_gpu_overlay(["card0", "renderD128"], False), "intel")
        self.assertEqual(setup_wizard.recommend_gpu_overlay(["renderD128"], True), "nvidia")
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "data"
            m = Path(td) / "media"
            sep, reason = setup_wizard.detect_storage_separation(str(d), str(m))
            self.assertFalse(sep)
            self.assertIn("same device", reason)

    def test_wizard_dry_run_write_env_and_no_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / ".env"
            script = str(SCRIPTS / "setup_wizard.py")

            # Dry-run creates no file
            cp_dry = subprocess.run(
                [sys.executable, script, "--non-interactive", "--env-output", str(target), "--profiles", "media-management,automation"],
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(cp_dry.returncode, 0, cp_dry.stderr + cp_dry.stdout)
            self.assertFalse(target.exists())
            self.assertIn("[DRY-RUN]", cp_dry.stdout)

            # --write-env without --yes on non-interactive stdin fails closed
            cp_no_yes = subprocess.run(
                [sys.executable, script, "--non-interactive", "--write-env", "--env-output", str(target)],
                stdin=subprocess.DEVNULL,
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertNotEqual(cp_no_yes.returncode, 0)
            self.assertFalse(target.exists())

            # Explicit --write-env --yes writes 0600 file with empty secrets and safe defaults
            cp_write = subprocess.run(
                [sys.executable, script, "--non-interactive", "--write-env", "--yes", "--env-output", str(target), "--timezone", "UTC"],
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(cp_write.returncode, 0, cp_write.stderr + cp_write.stdout)
            self.assertTrue(target.is_file())
            self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)
            content = target.read_text(encoding="utf-8")
            self.assertIn("BIND_ADDRESS=127.0.0.1", content)
            self.assertIn("MEDIA_SYNC_DRY_RUN=true", content)
            self.assertIn("MEDIA_SYNC_RETENTION_DELETE_ENABLED=false", content)
            self.assertIn("JELLYFIN_API_KEY=\n", content)

            # Refuses to overwrite existing .env without --force-overwrite
            cp_over = subprocess.run(
                [sys.executable, script, "--non-interactive", "--write-env", "--yes", "--env-output", str(target)],
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertNotEqual(cp_over.returncode, 0)


if __name__ == "__main__":
    unittest.main()
