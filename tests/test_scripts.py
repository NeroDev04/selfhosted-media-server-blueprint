"""Isolated tests for shell guards, collector, setup/maintenance dry-runs, and thermal script."""

from __future__ import annotations

import json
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

import cpu_thermal_limit as ctl  # noqa: E402


class ShellAndThermalTests(unittest.TestCase):
    def test_mount_guard_fails_closed_without_canary_and_succeeds_when_disabled(self) -> None:
        guard = SCRIPTS / "require_mount_entrypoint.sh"
        with tempfile.TemporaryDirectory() as td:
            env = {
                **os.environ,
                "MOUNT_GUARD_ENABLED": "true",
                "MOUNT_GUARD_PATH": str(Path(td) / "missing"),
                "MOUNT_GUARD_PARENT": td,
                "MOUNT_GUARD_CANARY": str(Path(td) / "missing" / ".mount_ok"),
                "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "true",
            }
            cp_fail = subprocess.run([str(guard), "--check"], env=env, text=True, capture_output=True, timeout=15)
            self.assertNotEqual(cp_fail.returncode, 0)

            env_same = {
                **env,
                "MOUNT_GUARD_PATH": td,
                "MOUNT_GUARD_CANARY": str(Path(td) / ".mount_ok"),
            }
            (Path(td) / ".mount_ok").write_text("ok\n", encoding="utf-8")
            cp_same = subprocess.run([str(guard), "--check"], env=env_same, text=True, capture_output=True, timeout=15)
            self.assertNotEqual(cp_same.returncode, 0)

            env_allow = {**env_same, "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "false"}
            cp_ok = subprocess.run([str(guard), "--check"], env=env_allow, text=True, capture_output=True, timeout=15)
            self.assertEqual(cp_ok.returncode, 0)

    def test_diun_collect_dedup_excludes_and_valid_json(self) -> None:
        collector = SCRIPTS / "diun_collect.sh"
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "pending.jsonl"
            lock = Path(td) / ".pending.lock"
            base = {
                **os.environ,
                "DIUN_PENDING_FILE": str(out),
                "DIUN_PENDING_LOCK": str(lock),
                "DIUN_EXCLUDE_PATTERN": "code-server,local-only",
            }
            env_excl = {**base, "DIUN_ENTRY_IMAGE": "lscr.io/linuxserver/code-server:1.0", "DIUN_ENTRY_DIGEST": "sha256:1"}
            subprocess.run([str(collector)], env=env_excl, check=True, timeout=15)
            self.assertFalse(out.exists())

            env_add = {
                **base,
                "DIUN_ENTRY_IMAGE": 'example.invalid/app:1.2"quote\\slash\tamp&\x07line1\nline2',
                "DIUN_ENTRY_DIGEST": "sha256:abc",
                "DIUN_ENTRY_STATUS": "update",
            }
            subprocess.run([str(collector)], env=env_add, check=True, timeout=15)
            subprocess.run([str(collector)], env=env_add, check=True, timeout=15)
            lines = out.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            parsed = json.loads(lines[0])
            self.assertEqual(parsed["image"], 'example.invalid/app:1.2"quote\\slash\tamp&line1\nline2')
            self.assertEqual(out.stat().st_mode & 0o777, 0o600)

    def test_docker_maintenance_defaults_to_dry_run_skip(self) -> None:
        script = SCRIPTS / "docker_maintenance.sh"
        cp = subprocess.run([str(script)], text=True, capture_output=True, timeout=15)
        self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
        self.assertIn("mode=dry-run", cp.stdout)
        self.assertIn("SKIP: container prune", cp.stdout)

    def test_setup_host_defaults_to_dry_run_and_rejects_placeholders(self) -> None:
        script = SCRIPTS / "setup_host.sh"
        cp = subprocess.run([str(script)], text=True, capture_output=True, timeout=15)
        self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
        self.assertIn("mode=dry-run", cp.stdout)

        # Unedited crontab.example contains <PROJECT_DIR>, so --install-cron must refuse
        cp_bad = subprocess.run([str(script), "--install-cron"], text=True, capture_output=True, timeout=15)
        self.assertNotEqual(cp_bad.returncode, 0)
        self.assertIn("PLACEHOLDER", cp_bad.stderr + cp_bad.stdout)

        # --profiles dry-run previews subdirs without creating them
        with tempfile.TemporaryDirectory() as td:
            env = {**os.environ, "CONFIG_DIR": str(Path(td) / "cfg"), "DATA_ROOT": str(Path(td) / "data"), "MEDIA_DIR": str(Path(td) / "media")}
            cp_prof = subprocess.run(
                [str(script), "--dry-run", "--profiles", "media-management,usenet"],
                env=env, text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(cp_prof.returncode, 0, cp_prof.stderr + cp_prof.stdout)
            self.assertIn("data/media", cp_prof.stdout)
            self.assertIn("radarr", cp_prof.stdout)
            self.assertIn("usenet/complete", cp_prof.stdout)
            self.assertFalse((Path(td) / "cfg").exists())

    def test_setup_host_create_canary_both_dirs_dedup_and_mount_safety(self) -> None:
        script = SCRIPTS / "setup_host.sh"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            media_dir = root / "media"
            base_env = {
                **os.environ,
                "CONFIG_DIR": str(root / "cfg"),
                "DATA_ROOT": str(data_dir),
                "MEDIA_DIR": str(media_dir),
                "TRANSCODE_DIR": str(root / "transcode"),
                "BACKUP_DIR": str(root / "backups"),
            }
            # 1. Dry-run previews both canaries without creating files
            cp_dry = subprocess.run(
                [str(script), "--dry-run", "--create-canary"],
                env={**base_env, "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "false"},
                text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(cp_dry.returncode, 0, cp_dry.stderr + cp_dry.stdout)
            self.assertIn(str(data_dir / ".mount_ok"), cp_dry.stdout)
            self.assertIn(str(media_dir / ".mount_ok"), cp_dry.stdout)
            self.assertFalse((data_dir / ".mount_ok").exists())
            self.assertFalse((media_dir / ".mount_ok").exists())

            # 2. Separate-device required on same filesystem (unmounted fallback) MUST refuse
            cp_refuse = subprocess.run(
                [str(script), "--apply", "--create-canary"],
                env={**base_env, "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "true"},
                text=True, capture_output=True, timeout=15,
            )
            self.assertNotEqual(cp_refuse.returncode, 0)
            self.assertIn("separate mounted device", cp_refuse.stderr)
            self.assertFalse((data_dir / ".mount_ok").exists())
            self.assertFalse((media_dir / ".mount_ok").exists())

            # 3. Single-disk opt-out creates BOTH sibling canaries
            cp_ok = subprocess.run(
                [str(script), "--apply", "--create-canary"],
                env={**base_env, "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "false"},
                text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(cp_ok.returncode, 0, cp_ok.stderr + cp_ok.stdout)
            self.assertTrue((data_dir / ".mount_ok").is_file())
            self.assertTrue((media_dir / ".mount_ok").is_file())

            # 4. Same path deduplicates to single touch
            cp_dedup = subprocess.run(
                [str(script), "--dry-run", "--create-canary"],
                env={**base_env, "MEDIA_DIR": str(data_dir), "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "false"},
                text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(cp_dedup.returncode, 0)
            self.assertEqual(cp_dedup.stdout.count(f"touch {data_dir}/.mount_ok"), 1)

            # 5. Symlink canary path is refused
            sym_root = root / "symdata"
            sym_root.mkdir()
            (sym_root / ".mount_ok").symlink_to(root / "target")
            cp_sym = subprocess.run(
                [str(script), "--apply", "--create-canary"],
                env={**base_env, "DATA_ROOT": str(sym_root), "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "false"},
                text=True, capture_output=True, timeout=15,
            )
            self.assertNotEqual(cp_sym.returncode, 0)
            self.assertIn("symlink", cp_sym.stderr.lower())

    def test_cpu_thermal_limit_with_synthetic_sysfs_dry_run(self) -> None:
        self.assertEqual(
            ctl.compute_limits(68000, 1800000, 5, min_khz=800000, max_khz=2000000, high_mc=68000, soft_mc=66000, cool_mc=64000),
            (800000, 0),
        )
        self.assertEqual(
            ctl.compute_limits(60000, 1200000, 9, min_khz=800000, max_khz=2000000, high_mc=68000, soft_mc=66000, cool_mc=64000),
            (1400000, 0),
        )

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            hwmon = t / "hwmon" / "hwmon0"
            hwmon.mkdir(parents=True)
            (hwmon / "name").write_text("coretemp\n", encoding="utf-8")
            (hwmon / "temp1_input").write_text("55000\n", encoding="utf-8")
            ctrl = t / "control"
            ctrl.mkdir()
            (ctrl / "gov0").write_text("powersave\n", encoding="utf-8")
            (ctrl / "max0").write_text("2000000\n", encoding="utf-8")
            env = {
                **os.environ,
                "HWMON_ROOT": str(t / "hwmon"),
                "CONTROL_DIR": str(ctrl),
                "THERMAL_APPLY": "false",
            }
            cp = subprocess.run(
                [sys.executable, str(SCRIPTS / "cpu_thermal_limit.py"), "--once"],
                env=env,
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
            self.assertIn("[dry-run]", cp.stdout)
            # Dry-run must leave synthetic control files untouched
            self.assertEqual((ctrl / "gov0").read_text(encoding="utf-8").strip(), "powersave")
            self.assertEqual((ctrl / "max0").read_text(encoding="utf-8").strip(), "2000000")

    def test_ffprobe_wrapper_template_installs_in_tempdir(self) -> None:
        wrapper = REPO_ROOT / "templates" / "jellyfin" / "custom-cont-init.d" / "20-ffprobe-wrapper.sh.example"
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "ffprobe"
            fake_bin.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*"\n', encoding="utf-8")
            os.chmod(fake_bin, 0o755)
            env = {
                **os.environ,
                "FFPROBE_BIN": str(fake_bin),
                "FFPROBE_REAL": f"{fake_bin}.real",
                "FFPROBE_PROBESIZE": "25M",
                "FFPROBE_ANALYZEDURATION": "5M",
            }
            subprocess.run(["bash", str(wrapper)], env=env, check=True, timeout=15)
            self.assertTrue(Path(f"{fake_bin}.real").is_file())
            cp = subprocess.run(
                [str(fake_bin), "-probesize", "999M", "-analyzeduration", "999M", "input.mkv"],
                text=True,
                capture_output=True,
                check=True,
                timeout=15,
            )
            self.assertEqual(cp.stdout.strip(), "-probesize 25M -analyzeduration 5M input.mkv")


if __name__ == "__main__":
    unittest.main()
