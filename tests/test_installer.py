"""Isolated synthetic clean-host tests for the guided installer schema, core engine, and CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import install as install_cli  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402


def _parse_env_example(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip()
    return values


def _fake_host_info() -> dict:
    return {
        "os": "Linux",
        "machine": "x86_64",
        "python": "3.12.3",
        "cpu_count": 4,
        "mem_total_mib": 16384,
        "root_free_gib": 120.0,
        "puid": 1000,
        "pgid": 1000,
        "docker_gid": "999",
        "video_gid": "44",
        "render_gid": "109",
        "dri_devices": ["renderD128"],
        "nvidia_device": False,
        "docker_available": True,
        "docker_compose_available": True,
        "ffprobe_available": False,
        "recommended_tier": "balanced",
        "suggested_gpu_overlay": "intel",
    }


class InstallerSchemaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.schema = ic.load_schema()
        self.env_example = _parse_env_example(REPO_ROOT / ".env.example")

    def test_schema_matches_compose_profiles_overlays_and_env_defaults(self) -> None:
        self.assertEqual(self.schema["schema_version"], "1.1.0")
        expected_profiles = {
            "media-management",
            "usenet",
            "requests",
            "retention",
            "quality-profiles",
            "automation",
            "monitoring",
            "updates",
            "autoheal",
            "remote-cloudflare",
            "remote-tailscale",
            "proxy",
            "tools",
        }
        schema_profiles = {p["id"] for p in self.schema["profiles"]}
        self.assertEqual(schema_profiles, expected_profiles)

        # Every overlay file in schema must exist on disk
        for ov in self.schema["overlays"]:
            ov_path = REPO_ROOT / ov["file"]
            self.assertTrue(ov_path.is_file(), f"Missing overlay file: {ov_path}")

        # Every overlay yml (excluding media-sync.Dockerfile) must be represented in schema
        disk_overlays = {f"compose/{p.name}" for p in (REPO_ROOT / "compose").glob("*.yml")}
        schema_overlay_files = {ov["file"] for ov in self.schema["overlays"]}
        self.assertEqual(schema_overlay_files, disk_overlays)

        # Every env-backed option/base field must match .env.example default
        for section in ("base_fields", "options"):
            for entry in self.schema[section]:
                ek = entry.get("env_key")
                if not ek:
                    continue
                self.assertIn(ek, self.env_example, f"{ek} missing from .env.example")
                expected_str = (
                    ("true" if entry["default"] else "false")
                    if isinstance(entry["default"], bool)
                    else str(entry["default"])
                )
                self.assertEqual(
                    str(self.env_example[ek]).lower() if isinstance(entry["default"], bool) else self.env_example[ek],
                    expected_str,
                    f"Schema default mismatch for {entry['id']} ({ek})",
                )
                self.assertTrue(entry["title"])
                self.assertTrue(entry["description"])

        for group in ("profiles", "overlays", "options", "host_actions"):
            for entry in self.schema[group]:
                for req_field in ("title", "description", "prerequisites", "impact", "default", "risk_level"):
                    self.assertIn(req_field, entry, f"{group}:{entry['id']} missing {req_field}")

    def test_default_config_is_valid_and_strictly_safe(self) -> None:
        cfg = ic.default_config(self.schema)
        val = ic.validate_config(cfg, self.schema)
        self.assertTrue(val["valid"], val["errors"])
        self.assertEqual(val["requires_confirmations"], [])
        self.assertEqual(cfg["profiles"], [])
        self.assertEqual(cfg["overlays"], [])
        self.assertEqual(cfg["base"]["bind_address"], "127.0.0.1")
        self.assertTrue(cfg["options"]["media_sync_dry_run"])
        self.assertFalse(cfg["options"]["retention_delete_enabled"])
        self.assertFalse(cfg["options"]["enable_auto_retention"])
        self.assertFalse(cfg["options"]["backup_include_env"])
        self.assertFalse(cfg["options"]["docker_prune_volumes"])

    def test_invalid_combinations_and_secret_rejection(self) -> None:
        # Conflicting GPU overlays
        cfg = ic.default_config(self.schema)
        cfg["overlays"] = ["gpu-intel", "gpu-nvidia"]
        val = ic.validate_config(cfg, self.schema)
        self.assertFalse(val["valid"])
        self.assertTrue(any("conflict" in e for e in val["errors"]))

        # integrity-hooks without usenet/media-management
        cfg = ic.default_config(self.schema)
        cfg["overlays"] = ["integrity-hooks"]
        val = ic.validate_config(cfg, self.schema)
        self.assertFalse(val["valid"])
        self.assertTrue(any("integrity-hooks" in e for e in val["errors"]))

        # Auto-retention without prerequisites
        cfg = ic.default_config(self.schema)
        cfg["options"]["enable_auto_retention"] = True
        val = ic.validate_config(cfg, self.schema)
        self.assertFalse(val["valid"])
        self.assertTrue(any("automation" in e for e in val["errors"]))
        self.assertTrue(any("retention_delete_enabled" in e for e in val["errors"]))

        # media_sync_dry_run=false without automation profile
        cfg = ic.default_config(self.schema)
        cfg["options"]["media_sync_dry_run"] = False
        val = ic.validate_config(cfg, self.schema)
        self.assertFalse(val["valid"])
        self.assertTrue(any("automation" in e for e in val["errors"]))

        # live cards without discord format
        cfg = ic.default_config(self.schema)
        cfg["profiles"] = ["automation"]
        cfg["options"]["media_sync_live_cards"] = True
        val = ic.validate_config(cfg, self.schema)
        self.assertFalse(val["valid"])
        self.assertTrue(any("discord" in e for e in val["errors"]))

        # Invalid storage stage ordering
        cfg = ic.default_config(self.schema)
        cfg["options"]["storage_stage1_trigger_pct"] = 92.0
        cfg["options"]["storage_stage2_trigger_pct"] = 90.0
        val = ic.validate_config(cfg, self.schema)
        self.assertFalse(val["valid"])
        self.assertTrue(any("strictly increase" in e for e in val["errors"]))

        # Control character / newline injection rejected
        cfg = ic.default_config(self.schema)
        cfg["base"]["timezone"] = "UTC\nJELLYFIN_API_KEY=injected"
        val = ic.validate_config(cfg, self.schema)
        self.assertFalse(val["valid"])
        self.assertTrue(any("control characters" in e for e in val["errors"]))

        # Secret keys forbidden in config JSON
        bad_raw = {"schema_version": "1.0.0", "base": {}, "JELLYFIN_API_KEY": "nope"}
        with self.assertRaises(ValueError):
            ic.normalize_config(bad_raw, self.schema)

        # Unknown option rejected
        with self.assertRaises(ValueError):
            ic.normalize_config({"options": {"nonexistent_opt": True}}, self.schema)

        # Non-loopback bind emits warning + confirmation requirement
        cfg = ic.default_config(self.schema)
        cfg["base"]["bind_address"] = "0.0.0.0"
        val = ic.validate_config(cfg, self.schema)
        self.assertTrue(val["valid"])
        self.assertTrue(any(c["id"] == "base.bind_address" for c in val["requires_confirmations"]))

        # create_mount_canary requires prepare_directories
        cfg = ic.default_config(self.schema)
        cfg["host_actions"]["create_mount_canary"] = True
        val = ic.validate_config(cfg, self.schema)
        self.assertFalse(val["valid"])
        self.assertTrue(any("prepare_directories" in e for e in val["errors"]))

    def test_all_supported_opt_ins_validate_when_dependencies_met(self) -> None:
        cfg = ic.default_config(self.schema)
        cfg["profiles"] = [p["id"] for p in self.schema["profiles"]]
        cfg["overlays"] = ["gpu-intel", "integrity-hooks", "thermal-linux"]
        for opt in self.schema["options"]:
            if opt["type"] == "bool":
                cfg["options"][opt["id"]] = opt["id"] != "media_sync_dry_run"
        cfg["options"]["notify_format"] = "discord"
        cfg["options"]["media_sync_live_cards_minimize_data"] = True
        cfg["host_actions"]["prepare_directories"] = True
        cfg["host_actions"]["create_mount_canary"] = True

        val = ic.validate_config(cfg, self.schema)
        self.assertTrue(val["valid"], val["errors"])
        self.assertTrue(len(val["requires_confirmations"]) >= 10)

        plan = ic.build_plan(cfg, self.schema, host_info=_fake_host_info())
        self.assertIn("-f compose/gpu-intel.yml", plan["compose_command"])
        self.assertIn("-f compose/integrity-hooks.yml", plan["compose_command"])
        self.assertIn("-f compose/thermal-linux-example.yml", plan["compose_command"])
        self.assertEqual(plan["env_overrides"]["NOTIFY_FORMAT"], "discord")
        self.assertEqual(plan["env_overrides"]["MEDIA_SYNC_ENABLE_AUTO_RETENTION"], "true")

    @unittest.skipUnless(shutil.which("docker"), "docker CLI not available")
    def test_integrity_hooks_overlay_valid_with_single_profile(self) -> None:
        cp = subprocess.run(
            [
                "docker", "compose",
                "-f", str(REPO_ROOT / "docker-compose.yml"),
                "-f", str(REPO_ROOT / "compose" / "integrity-hooks.yml"),
                "--profile", "usenet",
                "config", "--quiet",
            ],
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)


class InstallerCleanHostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.schema = ic.load_schema()
        self.env_out = self.root / ".env"
        self.state_out = self.root / "runtime" / "installer-state.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _base_paths(self) -> dict[str, str]:
        return {
            "timezone": "UTC",
            "config_dir": str(self.root / "config"),
            "data_root": str(self.root / "data"),
            "media_dir": str(self.root / "media"),
            "transcode_dir": str(self.root / "transcode"),
            "backup_dir": str(self.root / "backups"),
            "mirror_dir": "",
            "bind_address": "127.0.0.1",
            "mount_guard_require_separate_device": False,
            "tier": "compact",
        }

    def test_dry_run_base_install_creates_no_files(self) -> None:
        cfg = ic.default_config(self.schema)
        cfg["base"].update(self._base_paths())
        cfg["host_actions"]["prepare_directories"] = True
        cp = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "install.py"),
                "--config-json", json.dumps(cfg),
                "--env-output", str(self.env_out),
                "--state-file", str(self.state_out),
                "--dry-run", "--json",
            ],
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
        data = json.loads(cp.stdout)
        self.assertTrue(data["dry_run"])
        self.assertFalse(data["applied"])
        self.assertFalse(self.env_out.exists())
        self.assertFalse(self.state_out.exists())
        self.assertFalse((self.root / "config").exists())

    def test_apply_repeat_resume_secret_preservation_and_symlink_guard(self) -> None:
        cfg = ic.default_config(self.schema)
        cfg["base"].update(self._base_paths())
        cfg["profiles"] = ["media-management", "usenet", "automation"]
        cfg["overlays"] = ["integrity-hooks"]
        cfg["options"]["enable_favorite_sync"] = True
        cfg["host_actions"]["prepare_directories"] = True
        cfg["host_actions"]["create_mount_canary"] = True

        # Non-interactive --apply without --yes fails closed
        cp_no_yes = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "install.py"),
                "--config-json", json.dumps(cfg),
                "--env-output", str(self.env_out),
                "--state-file", str(self.state_out),
                "--apply", "--json",
            ],
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(cp_no_yes.returncode, 2)
        self.assertFalse(self.env_out.exists())

        # Clean apply creates 0600 .env, 0600 state (zero secrets), and directories via setup_host.sh
        cp_apply = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "install.py"),
                "--config-json", json.dumps(cfg),
                "--env-output", str(self.env_out),
                "--state-file", str(self.state_out),
                "--apply", "--yes", "--json",
            ],
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp_apply.returncode, 0, cp_apply.stderr + cp_apply.stdout)
        res = json.loads(cp_apply.stdout)
        self.assertTrue(res["applied"])
        self.assertEqual(os.stat(self.env_out).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.state_out).st_mode & 0o777, 0o600)
        self.assertTrue((self.root / "config" / "radarr").is_dir())
        self.assertTrue((self.root / "config" / "sabnzbd").is_dir())
        self.assertTrue((self.root / "data" / ".mount_ok").is_file())
        self.assertTrue((self.root / "media" / ".mount_ok").is_file())
        self.assertIn("MEDIA_SYNC_ENABLE_FAVORITE_SYNC=true", self.env_out.read_text(encoding="utf-8"))
        self.assertIn("JELLYFIN_API_KEY=\n", self.env_out.read_text(encoding="utf-8"))
        self.assertNotIn("API_KEY", self.state_out.read_text(encoding="utf-8"))

        # Re-running without --allow-overwrite refuses to overwrite .env
        cp_refuse = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "install.py"),
                "--resume",
                "--env-output", str(self.env_out),
                "--state-file", str(self.state_out),
                "--apply", "--yes", "--json",
            ],
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(cp_refuse.returncode, 1)
        self.assertIn("already exists", json.loads(cp_refuse.stdout)["error"])

        # Add a synthetic local secret to .env and verify resume + --allow-overwrite preserves it without echoing
        synth_secret = "SYNTHETIC_LOCAL_ONLY_KEY_12345"
        env_text = self.env_out.read_text(encoding="utf-8").replace(
            "JELLYFIN_API_KEY=\n", f"JELLYFIN_API_KEY={synth_secret}\n"
        )
        self.env_out.write_text(env_text, encoding="utf-8")

        cp_resume = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "install.py"),
                "--resume",
                "--set", "notify_format=discord",
                "--env-output", str(self.env_out),
                "--state-file", str(self.state_out),
                "--apply", "--yes", "--allow-overwrite", "--json",
            ],
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp_resume.returncode, 0, cp_resume.stderr + cp_resume.stdout)
        self.assertNotIn(synth_secret, cp_resume.stdout)
        self.assertNotIn(synth_secret, cp_resume.stderr)
        self.assertNotIn(synth_secret, self.state_out.read_text(encoding="utf-8"))
        updated_env = self.env_out.read_text(encoding="utf-8")
        self.assertIn(f"JELLYFIN_API_KEY={synth_secret}\n", updated_env)
        self.assertIn("NOTIFY_FORMAT=discord\n", updated_env)
        resume_data = json.loads(cp_resume.stdout)
        self.assertEqual(resume_data["plan"]["existing_env_preserved_secrets_count"], 1)
        self.assertTrue(Path(resume_data["backup_env_path"]).is_file())
        self.assertEqual(os.stat(resume_data["backup_env_path"]).st_mode & 0o777, 0o600)

        # Refuse symlink target
        sym_target = self.root / "real_secret.txt"
        sym_target.write_text("do-not-touch", encoding="utf-8")
        sym_env = self.root / "symlink.env"
        os.symlink(sym_target, sym_env)
        with self.assertRaises(ValueError):
            ic.apply_plan(
                cfg,
                self.schema,
                env_output=sym_env,
                state_output=self.state_out,
                dry_run=False,
                allow_overwrite=True,
            )
        self.assertEqual(sym_target.read_text(encoding="utf-8"), "do-not-touch")

    def test_risky_option_requires_confirm_risky_flag(self) -> None:
        cfg = ic.default_config(self.schema)
        cfg["base"].update(self._base_paths())
        cfg["profiles"] = ["autoheal"]
        cp_blocked = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "install.py"),
                "--config-json", json.dumps(cfg),
                "--env-output", str(self.env_out),
                "--state-file", str(self.state_out),
                "--apply", "--yes", "--json",
            ],
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(cp_blocked.returncode, 1)
        self.assertIn("confirm-risky", json.loads(cp_blocked.stdout)["error"])
        self.assertFalse(self.env_out.exists())

        cp_ok = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "install.py"),
                "--config-json", json.dumps(cfg),
                "--env-output", str(self.env_out),
                "--state-file", str(self.state_out),
                "--apply", "--yes", "--confirm-risky", "--json",
            ],
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(cp_ok.returncode, 0, cp_ok.stderr + cp_ok.stdout)
        self.assertTrue(self.env_out.is_file())

    def test_interactive_abort_and_schema_cli_commands(self) -> None:
        # Abort on first interactive prompt writes nothing
        with mock.patch("builtins.input", return_value="q"):
            with mock.patch.object(sys.stdin, "isatty", return_value=True):
                rc = install_cli.main(
                    ["--env-output", str(self.env_out), "--state-file", str(self.state_out)]
                )
        self.assertEqual(rc, 0)
        self.assertFalse(self.env_out.exists())
        self.assertFalse(self.state_out.exists())

        # --dump-schema and --check-prereqs --json work cleanly
        cp_schema = subprocess.run(
            [sys.executable, str(SCRIPTS / "install.py"), "--dump-schema"],
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(cp_schema.returncode, 0)
        self.assertEqual(json.loads(cp_schema.stdout)["schema_version"], "1.1.0")

        cp_pre = subprocess.run(
            [sys.executable, str(SCRIPTS / "install.py"), "--check-prereqs", "--json"],
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(cp_pre.returncode, 0)
        self.assertIn("checks", json.loads(cp_pre.stdout))

    def test_interactive_happy_path_writes_only_after_final_confirmation(self) -> None:
        # Answers for: base fields (10 fields), profiles (n), overlays (n), advanced (n),
        # prepare_dirs (n), apply now (y), final confirmation (n -> abort cleanly!)
        answers_refuse = [
            "UTC",
            str(self.root / "config"),
            str(self.root / "data"),
            str(self.root / "media"),
            str(self.root / "transcode"),
            str(self.root / "backups"),
            "",
            "127.0.0.1",
            "n",
            "compact",
            "n",
            "n",
            "n",
            "n",
            "y",
            "n",
        ]
        with mock.patch("builtins.input", side_effect=answers_refuse):
            with mock.patch.object(sys.stdin, "isatty", return_value=True):
                rc1 = install_cli.main(
                    ["--env-output", str(self.env_out), "--state-file", str(self.state_out)]
                )
        self.assertEqual(rc1, 0)
        self.assertFalse(self.env_out.exists())

        answers_accept = answers_refuse[:-1] + ["y", ""]
        with mock.patch("builtins.input", side_effect=answers_accept):
            with mock.patch.object(sys.stdin, "isatty", return_value=True):
                rc2 = install_cli.main(
                    ["--env-output", str(self.env_out), "--state-file", str(self.state_out)]
                )
        self.assertEqual(rc2, 0)
        self.assertTrue(self.env_out.is_file())
        self.assertTrue(self.state_out.is_file())
        self.assertEqual(os.stat(self.env_out).st_mode & 0o777, 0o600)


class InstallerOptionalStartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.schema = ic.load_schema()
        self.env_out = self.root / ".env"
        self.state_out = self.root / "runtime" / "installer-state.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _base_cfg(self, *, profiles: list[str] | None = None, overlays: list[str] | None = None) -> dict:
        cfg = ic.default_config(self.schema)
        cfg["base"].update({
            "timezone": "UTC",
            "config_dir": str(self.root / "config"),
            "data_root": str(self.root / "data"),
            "media_dir": str(self.root / "media"),
            "transcode_dir": str(self.root / "transcode"),
            "backup_dir": str(self.root / "backups"),
            "mirror_dir": "",
            "bind_address": "127.0.0.1",
            "mount_guard_require_separate_device": False,
            "tier": "compact",
        })
        cfg["profiles"] = list(profiles or [])
        cfg["overlays"] = list(overlays or [])
        return cfg

    def _write_canaries(self) -> None:
        (self.root / "data" / "media").mkdir(parents=True, exist_ok=True)
        for sub in ("data", "media"):
            p = self.root / sub / ".mount_ok"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("", encoding="utf-8")

    def test_start_refused_in_dry_run_and_skipped_on_plain_apply(self) -> None:
        cfg = self._base_cfg(profiles=["media-management"])
        cp_dry = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "install.py"),
                "--config-json", json.dumps(cfg),
                "--env-output", str(self.env_out),
                "--state-file", str(self.state_out),
                "--dry-run", "--start-stack", "--json",
            ],
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(cp_dry.returncode, 2)
        self.assertFalse(json.loads(cp_dry.stdout)["started"])
        self.assertFalse(self.env_out.exists())

        cp_apply = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "install.py"),
                "--config-json", json.dumps(cfg),
                "--env-output", str(self.env_out),
                "--state-file", str(self.state_out),
                "--apply", "--yes", "--json",
            ],
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(cp_apply.returncode, 0, cp_apply.stderr + cp_apply.stdout)
        data = json.loads(cp_apply.stdout)
        self.assertTrue(data["applied"])
        self.assertFalse(data["start_result"]["started"])
        self.assertTrue(data["start_result"]["skipped"])
        self.assertEqual(data["start_result"]["reason"], "not_requested")

    def test_start_readiness_blocks_missing_prereqs_without_leaking_secrets(self) -> None:
        cfg = self._base_cfg(profiles=["tools", "remote-cloudflare", "monitoring", "proxy"])
        res = ic.apply_plan(
            cfg,
            self.schema,
            env_output=self.env_out,
            state_output=self.state_out,
            dry_run=False,
            confirm_risky=True,
            run_host_setup=False,
        )
        self.assertTrue(res["applied"])
        calls: list[list[str]] = []

        def fake_runner(cmd, **_kw):
            calls.append(list(cmd))
            if "info" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "daemon down")
            if "version" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "no compose")
            return subprocess.CompletedProcess(cmd, 1, "", "bad config")

        rd = ic.check_start_readiness(
            res["plan"],
            env_output=self.env_out,
            repo_root=REPO_ROOT,
            runner=fake_runner,
            which=lambda _name: "/usr/bin/docker",
        )
        self.assertFalse(rd["ready"])
        joined = "\n".join(rd["blockers"])
        for expected in (
            "CODE_SERVER_PASSWORD",
            "CLOUDFLARE_TUNNEL_TOKEN",
            "BESZEL_AGENT_KEY",
            "BESZEL_AGENT_TOKEN",
            "Caddyfile",
            "DATA_ROOT",
            "MEDIA_DIR",
            "Docker daemon",
            "Docker Compose plugin",
            "failed validation",
        ):
            self.assertIn(expected, joined)
        self.assertFalse(any("up" in c for c in calls))

        # No docker binary on PATH
        rd_nodocker = ic.check_start_readiness(
            res["plan"],
            env_output=self.env_out,
            repo_root=REPO_ROOT,
            runner=fake_runner,
            which=lambda _name: None,
        )
        self.assertFalse(rd_nodocker["ready"])
        self.assertTrue(any("not found on PATH" in b for b in rd_nodocker["blockers"]))

    def test_start_stack_exact_profiles_overlays_and_error_sanitization(self) -> None:
        cfg = self._base_cfg(
            profiles=["media-management", "usenet"],
            overlays=["integrity-hooks"],
        )
        res = ic.apply_plan(
            cfg,
            self.schema,
            env_output=self.env_out,
            state_output=self.state_out,
            dry_run=False,
            run_host_setup=False,
        )
        self.assertTrue(res["applied"])
        self._write_canaries()
        # Separate-device guard blocks when enabled and dirs share a device
        env_sep = self.env_out.read_text(encoding="utf-8").replace(
            "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false",
            "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true",
        )
        self.env_out.write_text(env_sep, encoding="utf-8")
        rd_sep = ic.check_start_readiness(
            res["plan"],
            env_output=self.env_out,
            repo_root=REPO_ROOT,
            runner=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "27.0", ""),
            which=lambda _name: "/usr/bin/docker",
        )
        self.assertFalse(rd_sep["ready"])
        self.assertTrue(any("distinct devices" in b for b in rd_sep["blockers"]))

        # Switch back to single-disk synthetic mode and verify exact up -d command
        self.env_out.write_text(
            env_sep.replace(
                "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true",
                "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false",
            ),
            encoding="utf-8",
        )
        captured: list[list[str]] = []

        def ok_runner(cmd, **_kw):
            captured.append(list(cmd))
            if cmd[:3] == ["docker", "ps", "-a"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["docker", "network", "inspect"]:
                return subprocess.CompletedProcess(cmd, 1, "", "Error response from daemon: network not found")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        st_ok = ic.start_stack(
            res["plan"],
            env_output=self.env_out,
            repo_root=REPO_ROOT,
            dry_run=False,
            start_requested=True,
            runner=ok_runner,
            which=lambda _name: "/usr/bin/docker",
        )
        self.assertTrue(st_ok["started"])
        up_cmd = captured[-1]
        self.assertEqual(up_cmd[:4], ["docker", "compose", "--env-file", str(self.env_out)])
        self.assertIn(str(REPO_ROOT / "docker-compose.yml"), up_cmd)
        self.assertIn(str(REPO_ROOT / "compose" / "integrity-hooks.yml"), up_cmd)
        self.assertIn("--profile", up_cmd)
        self.assertIn("media-management", up_cmd)
        self.assertIn("usenet", up_cmd)
        self.assertNotIn("monitoring", up_cmd)
        self.assertNotIn("--remove-orphans", up_cmd)
        self.assertNotIn("down", up_cmd)
        self.assertEqual(up_cmd[-2:], ["up", "-d"])

        # Simulate docker compose up failure with long pull prefix + secret text and verify tail & sanitization
        long_pull_prefix = ("Pulling fs layer 0B\n" * 40)
        def fail_up_runner(cmd, **_kw):
            if cmd[-2:] == ["up", "-d"]:
                return subprocess.CompletedProcess(cmd, 1, "", long_pull_prefix + "boom api_key=SECRET_XYZ99")
            if cmd[:3] == ["docker", "ps", "-a"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["docker", "network", "inspect"]:
                return subprocess.CompletedProcess(cmd, 1, "", "Error response from daemon: no such network")
            return subprocess.CompletedProcess(cmd, 0, "27.0", "")

        st_fail = ic.start_stack(
            res["plan"],
            env_output=self.env_out,
            repo_root=REPO_ROOT,
            dry_run=False,
            start_requested=True,
            runner=fail_up_runner,
            which=lambda _name: "/usr/bin/docker",
        )
        self.assertFalse(st_fail["started"])
        self.assertEqual(st_fail["reason"], "compose_up_failed")
        self.assertIn("docker compose up failed (exit 1):", st_fail["error"])
        self.assertIn("run the command locally to inspect details", st_fail["error"])
        self.assertNotIn("boom", st_fail["error"])
        self.assertNotIn("SECRET_XYZ99", st_fail["error"])
        self.assertTrue(st_fail["manual_next_steps"])

    def test_env_numeric_equality_avoids_false_float_diffs(self) -> None:
        self.assertTrue(ic._env_values_equal("80", "80.0"))
        self.assertTrue(ic._env_values_equal("90.0", "90"))
        self.assertFalse(ic._env_values_equal("007", "7"))
        self.assertFalse(ic._env_values_equal("true", "1"))
        self.assertFalse(ic._env_values_equal("80", "85"))
        plan = ic.build_plan(ic.default_config(ic.load_schema()), ic.load_schema(), env_example=REPO_ROOT / ".env.example")
        self.assertNotIn("STORAGE_STAGE1_TRIGGER_PCT", plan["env_changes_vs_example"])
        self.assertNotIn("STORAGE_STAGE2_TRIGGER_PCT", plan["env_changes_vs_example"])
        self.assertNotIn("STORAGE_STAGE3_TRIGGER_PCT", plan["env_changes_vs_example"])

    def test_interactive_start_defaults_no_and_opt_in_starts_only_after_apply(self) -> None:
        base_answers = [
            "UTC",
            str(self.root / "config"),
            str(self.root / "data"),
            str(self.root / "media"),
            str(self.root / "transcode"),
            str(self.root / "backups"),
            "",
            "127.0.0.1",
            "n",
            "compact",
            "n",
            "n",
            "n",
            "n",
            "y",
            "y",
        ]
        # Default empty answer to start prompt -> does NOT start
        with mock.patch("builtins.input", side_effect=base_answers + [""]):
            with mock.patch.object(sys.stdin, "isatty", return_value=True):
                with mock.patch.object(ic, "start_stack") as m_start:
                    rc = install_cli.main(
                        ["--env-output", str(self.env_out), "--state-file", str(self.state_out)]
                    )
        self.assertEqual(rc, 0)
        m_start.assert_not_called()

        # Explicit "y" to separate start prompt calls start_stack with start_requested=True
        fresh_state = self.root / "runtime" / "installer-state-2.json"
        with mock.patch("builtins.input", side_effect=base_answers + ["y"]):
            with mock.patch.object(sys.stdin, "isatty", return_value=True):
                with mock.patch.object(
                    ic,
                    "start_stack",
                    return_value={
                        "started": True,
                        "skipped": False,
                        "compose_command_display": "docker compose up -d",
                        "readiness": {"blockers": [], "warnings": []},
                    },
                ) as m_start:
                    rc2 = install_cli.main(
                        ["--env-output", str(self.env_out), "--state-file", str(fresh_state), "--allow-overwrite"]
                    )
        self.assertEqual(rc2, 0)
        m_start.assert_called_once()
        self.assertTrue(m_start.call_args.kwargs["start_requested"])
        self.assertFalse(m_start.call_args.kwargs["dry_run"])

    def test_schema_1_1_0_backwards_compat_and_new_option_validation(self) -> None:
        schema = ic.load_schema()
        self.assertEqual(schema["schema_version"], "1.1.0")

        # Legacy 1.0.0 configs load cleanly and normalize forward to 1.1.0
        legacy = ic.default_config(schema)
        legacy["schema_version"] = "1.0.0"
        legacy["base"]["config_dir"] = str(self.root / "config")
        legacy["base"]["data_root"] = str(self.root / "data")
        legacy["base"]["media_dir"] = str(self.root / "media")
        legacy["base"]["transcode_dir"] = str(self.root / "transcode")
        legacy["base"]["backup_dir"] = str(self.root / "backups")
        norm = ic.normalize_config(legacy, schema)
        self.assertEqual(norm["schema_version"], "1.1.0")
        opts = norm["options"]
        self.assertEqual(opts["media_sync_lang"], "en")
        self.assertEqual(opts["notify_lang"], "")
        self.assertIs(opts["media_sync_install_banners"], False)
        self.assertEqual(opts["media_sync_live_cards_mode"], "simple")
        self.assertIs(opts["media_sync_live_cards_show_requester"], False)
        self.assertIs(opts["media_sync_live_cards_show_storage"], False)
        self.assertEqual(
            opts["media_sync_live_cards_poster_hosts"],
            "image.tmdb.org,images.tmdb.org,artworks.thetvdb.com",
        )
        self.assertEqual(opts["recyclarr_mem_limit"], "384m")

        # Unsupported future or unhashable schema versions must fail closed with ValueError (not TypeError -> HTTP 500)
        for bad_ver_val in ("2.0.0", ["1.0.0"], {"v": "1.0.0"}, 110, None):
            bad_ver = dict(legacy, schema_version=bad_ver_val)
            with self.assertRaises(ValueError):
                ic.normalize_config(bad_ver, schema)

        # Poster host allowlist rejects wildcards, schemes, paths, and whitespace inside hostnames
        for bad_hosts in ("*", "https://image.tmdb.org", "image.tmdb.org/img", "bad host.org", "image.tmdb.org,"):
            cfg = json.loads(json.dumps(norm))
            cfg["options"]["media_sync_live_cards_poster_hosts"] = bad_hosts
            res = ic.validate_config(cfg, schema)
            self.assertTrue(any("media_sync_live_cards_poster_hosts" in e for e in res["errors"]), (bad_hosts, res))

        for good_hosts in ("", "image.tmdb.org, artworks.thetvdb.com"):
            cfg = json.loads(json.dumps(norm))
            cfg["options"]["media_sync_live_cards_poster_hosts"] = good_hosts
            res = ic.validate_config(cfg, schema)
            self.assertFalse(any("media_sync_live_cards_poster_hosts" in e for e in res["errors"]), (good_hosts, res))

        # Recyclarr mem limit validation & <384m advisory warning (translated in DE)
        for bad_mem in ("foo", "0m", "384", "-384m"):
            cfg = json.loads(json.dumps(norm))
            cfg["options"]["recyclarr_mem_limit"] = bad_mem
            res = ic.validate_config(cfg, schema)
            self.assertTrue(any("recyclarr_mem_limit" in e for e in res["errors"]), (bad_mem, res))

        cfg_low = json.loads(json.dumps(norm))
        cfg_low["profiles"] = ["quality-profiles"]
        cfg_low["options"]["recyclarr_mem_limit"] = "128m"
        res_low = ic.validate_config(cfg_low, schema)
        self.assertEqual(res_low["errors"], [])
        self.assertTrue(any("RECYCLARR_MEM_LIMIT below 384m" in w for w in res_low["warnings"]), res_low)

        for ok_mem in ("384m", "393216k", "1g"):
            cfg_ok = json.loads(json.dumps(norm))
            cfg_ok["profiles"] = ["quality-profiles"]
            cfg_ok["options"]["recyclarr_mem_limit"] = ok_mem
            res_ok = ic.validate_config(cfg_ok, schema)
            self.assertEqual(res_ok["errors"], [], (ok_mem, res_ok))
            self.assertFalse(any("RECYCLARR_MEM_LIMIT below 384m" in w for w in res_ok["warnings"]), (ok_mem, res_ok))


if __name__ == "__main__":
    unittest.main()
