"""Isolated synthetic tests for read-only CLI doctor (#1) and apply recovery/lock (#7)."""

from __future__ import annotations

import fcntl
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import install as install_cli  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402
from toolkit import installer_doctor as doctor  # noqa: E402


def _fake_cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["fake"], returncode=returncode, stdout=stdout, stderr=stderr)


def _snapshot_tree(root: Path) -> dict[str, tuple[int, bytes]]:
    snap: dict[str, tuple[int, bytes]] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_symlink():
            snap[rel] = (-1, os.readlink(p).encode("utf-8"))
        elif p.is_file():
            snap[rel] = (p.stat().st_mode & 0o777, p.read_bytes())
        else:
            snap[rel] = (0, b"<dir>")
    return snap


class _LocalHealthHandler(BaseHTTPRequestHandler):
    status_map: dict[str, int] = {}

    def do_GET(self) -> None:  # noqa: N802
        code = self.status_map.get(self.path, 200)
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Healthy" if code == 200 else b"Bad")

    def log_message(self, _fmt: str, *_args: object) -> None:
        return


class RecoveryAndLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.schema = ic.load_schema()
        self.env_example = REPO_ROOT / ".env.example"
        self.env_out = self.base / ".env"
        self.state_out = self.base / "runtime" / "installer-state.json"
        self.rec_path = ic.recovery_path_for(self.state_out)
        self.lock_path = ic.lock_path_for(self.state_out)
        self.secret = "SYNTH_SUPER_SECRET_NEVER_ECHO_98765"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _base_cfg(self, *, profiles: list[str] | None = None, prepare_dirs: bool = False) -> dict:
        cfg = ic.default_config(self.schema)
        cfg["profiles"] = profiles or []
        cfg["base"]["config_dir"] = str(self.base / "cfg")
        cfg["base"]["data_root"] = str(self.base / "data")
        cfg["base"]["media_dir"] = str(self.base / "media")
        cfg["base"]["transcode_dir"] = str(self.base / "transcode")
        cfg["base"]["backup_dir"] = str(self.base / "backup")
        cfg["base"]["mount_guard_require_separate_device"] = False
        cfg["host_actions"]["prepare_directories"] = prepare_dirs
        cfg["host_actions"]["create_mount_canary"] = False
        return cfg

    def test_dry_run_creates_zero_files_and_fresh_apply_completes_0600(self) -> None:
        cfg = self._base_cfg()
        res_dry = ic.apply_plan(
            cfg, self.schema,
            env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
            dry_run=True, run_host_setup=False,
        )
        self.assertFalse(res_dry["applied"])
        self.assertFalse(self.env_out.exists())
        self.assertFalse(self.state_out.exists())
        self.assertFalse(self.rec_path.exists())
        self.assertFalse(self.lock_path.exists())

        res_ok = ic.apply_plan(
            cfg, self.schema,
            env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
            dry_run=False, run_host_setup=False,
        )
        self.assertTrue(res_ok["applied"], res_ok["error"])
        for p in (self.env_out, self.state_out, self.rec_path, self.lock_path):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, f"{p} should be 0600")
        rec = json.loads(self.rec_path.read_text(encoding="utf-8"))
        self.assertFalse(rec["install_in_progress"])
        self.assertEqual(rec["phase"], "completed")
        self.assertEqual(rec["plan_sha256"], res_ok["plan"]["plan_sha256"])

        # Legacy config loader stays 100% compatible with state file
        loaded = ic.load_config_file(self.state_out, self.schema)
        self.assertEqual(loaded["base"]["data_root"], cfg["base"]["data_root"])

    def test_real_sigkill_crash_at_env_written_and_safe_resume(self) -> None:
        cfg = self._base_cfg(profiles=["media-management"])
        cfg_file = self.base / "cfg.json"
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

        # Seed existing .env with a secret to verify preservation & zero leak in journal
        self.env_out.write_text(f"JELLYFIN_API_KEY={self.secret}\n", encoding="utf-8")
        os.chmod(self.env_out, 0o600)

        crash_code = f"""
import os, signal, sys
from pathlib import Path
sys.path.insert(0, {str(SCRIPTS_DIR)!r})
from toolkit import installer_core as ic
schema = ic.load_schema()
cfg = ic.load_config_file(Path({str(cfg_file)!r}), schema)
def boom(phase):
    if phase == "env_written":
        os.kill(os.getpid(), signal.SIGKILL)
ic.apply_plan(
    cfg, schema,
    env_example=Path({str(self.env_example)!r}),
    env_output=Path({str(self.env_out)!r}),
    state_output=Path({str(self.state_out)!r}),
    dry_run=False, allow_overwrite=True, run_host_setup=False, step_hook=boom,
)
"""
        cp = subprocess.run([sys.executable, "-c", crash_code], capture_output=True, text=True, check=False)
        self.assertEqual(cp.returncode, -signal.SIGKILL)

        # Kernel released flock; journal stays incomplete with 0600 and zero secrets
        rec_raw = self.rec_path.read_text(encoding="utf-8")
        self.assertNotIn(self.secret, rec_raw)
        rec = json.loads(rec_raw)
        self.assertTrue(rec["install_in_progress"])
        self.assertEqual(rec["phase"], "env_written")
        self.assertIn("env_backed_up", rec["completed_steps"])
        self.assertIn("env_written", rec["completed_steps"])
        self.assertEqual(stat.S_IMODE(self.rec_path.stat().st_mode), 0o600)
        bak_before = rec["backup_env_path"]
        self.assertTrue(Path(bak_before).is_file())

        # Doctor detects incomplete strictly read-only
        snap_before = _snapshot_tree(self.base)
        rep = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            runner=lambda *_a, **_k: _fake_cp(0, ""), which=lambda _n: "/usr/bin/docker",
        )
        self.assertEqual(rep["install_state"], "incomplete")
        self.assertEqual(rep["exit_code"], doctor.EXIT_INCOMPLETE)
        self.assertEqual(snap_before, _snapshot_tree(self.base))
        self.assertNotIn(self.secret, json.dumps(rep))

        # Ordinary apply without --resume is refused!
        res_no_resume = ic.apply_plan(
            cfg, self.schema,
            env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
            dry_run=False, allow_overwrite=True, run_host_setup=False, resume=False,
        )
        self.assertFalse(res_no_resume["applied"])
        self.assertIn("incomplete", res_no_resume["error"])

        # Resume with DIFFERENT config/plan hash is refused!
        cfg_changed = self._base_cfg(profiles=["media-management", "usenet"])
        res_diff = ic.apply_plan(
            cfg_changed, self.schema,
            env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
            dry_run=False, allow_overwrite=True, run_host_setup=False, resume=True,
        )
        self.assertFalse(res_diff["applied"])
        self.assertIn("hash differs", res_diff["error"])

        # Resume with MATCHING config skips already-written .env and completes without duplicate backup!
        env_mtime_before = self.env_out.stat().st_mtime_ns
        res_resume = ic.apply_plan(
            cfg, self.schema,
            env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
            dry_run=False, allow_overwrite=False, run_host_setup=False, resume=True,
        )
        self.assertTrue(res_resume["applied"], res_resume["error"])
        self.assertEqual(self.env_out.stat().st_mtime_ns, env_mtime_before)
        self.assertIn(f"skipped_already_written_env:{self.env_out}", res_resume["actions_taken"])
        self.assertEqual(len(list(self.base.glob(".env.bak.*"))), 1)
        self.assertIn(self.secret, self.env_out.read_text(encoding="utf-8"))
        self.assertFalse(json.loads(self.rec_path.read_text(encoding="utf-8"))["install_in_progress"])

    def test_interrupt_external_edit_lock_and_symlink_guards(self) -> None:
        cfg = self._base_cfg()

        # 1. KeyboardInterrupt (SIGINT) keeps install_in_progress=True
        def raise_sigint(phase: str) -> None:
            if phase == "started":
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            ic.apply_plan(
                cfg, self.schema,
                env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
                dry_run=False, run_host_setup=False, step_hook=raise_sigint,
            )
        self.assertTrue(json.loads(self.rec_path.read_text(encoding="utf-8"))["install_in_progress"])

        # 2. Resume after external .env edit is refused!
        self.env_out.write_text("JELLYFIN_PORT=9999\n", encoding="utf-8")
        # Force env_written marker with a different recorded hash to simulate post-write external edit
        rec = json.loads(self.rec_path.read_text(encoding="utf-8"))
        rec["env_sha256_before"] = "0" * 64
        rec["env_sha256_after"] = "1" * 64
        self.rec_path.write_text(json.dumps(rec), encoding="utf-8")
        res_ext = ic.apply_plan(
            cfg, self.schema,
            env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
            dry_run=False, allow_overwrite=True, run_host_setup=False, resume=True,
        )
        self.assertFalse(res_ext["applied"])
        self.assertIn("modified externally", res_ext["error"])

        # 3. Exclusive flock blocks concurrent apply/resume
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("w", encoding="utf-8") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            res_locked = ic.apply_plan(
                cfg, self.schema,
                env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
                dry_run=False, allow_overwrite=True, run_host_setup=False, resume=True,
            )
            self.assertFalse(res_locked["applied"])
            self.assertIn("holds the lock", res_locked["error"])
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

        # 4. Symlinked recovery journal refused by both apply (ValueError) and doctor (inconsistent)
        real_rec = self.base / "real_rec.json"
        self.rec_path.replace(real_rec)
        os.symlink(real_rec, self.rec_path)
        with self.assertRaises(ValueError):
            ic.apply_plan(
                cfg, self.schema,
                env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
                dry_run=False, allow_overwrite=True, run_host_setup=False, resume=True,
            )
        rep_sym = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            runner=lambda *_a, **_k: _fake_cp(0, ""), which=lambda _n: None,
        )
        self.assertEqual(rep_sym["install_state"], "inconsistent")

        # 5. Risky option still requires CONFIRM even with --resume
        self.rec_path.unlink()
        risky_cfg = self._base_cfg()
        risky_cfg["profiles"] = ["autoheal"]
        res_risky = ic.apply_plan(
            risky_cfg, self.schema,
            env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
            dry_run=False, allow_overwrite=True, confirm_risky=False, run_host_setup=False, resume=True,
        )
        self.assertFalse(res_risky["applied"])
        self.assertIn("--confirm-risky", res_risky["error"])

    def test_host_setup_failure_leaves_incomplete_and_resumes_cleanly(self) -> None:
        cfg = self._base_cfg(prepare_dirs=True)
        # Missing setup_host.sh under fake repo_root fails after state_written
        res_fail = ic.apply_plan(
            cfg, self.schema,
            env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
            repo_root=self.base / "missing-repo",
            dry_run=False, run_host_setup=True,
        )
        self.assertFalse(res_fail["applied"])
        rec = json.loads(self.rec_path.read_text(encoding="utf-8"))
        self.assertTrue(rec["install_in_progress"])
        self.assertEqual(rec["phase"], "host_setup_failed")

        # Resume with real repo_root completes directories cleanly without rewriting .env/state
        res_ok = ic.apply_plan(
            cfg, self.schema,
            env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
            repo_root=REPO_ROOT,
            dry_run=False, run_host_setup=True, resume=True,
        )
        self.assertTrue(res_ok["applied"], res_ok["error"])
        self.assertIn("ran_setup_host_apply", res_ok["actions_taken"])
        self.assertIn(f"skipped_already_written_env:{self.env_out}", res_ok["actions_taken"])
        self.assertIn(f"skipped_already_written_state:{self.state_out}", res_ok["actions_taken"])
        self.assertTrue((self.base / "data").is_dir())
        self.assertFalse(json.loads(self.rec_path.read_text(encoding="utf-8"))["install_in_progress"])


class DoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.schema = ic.load_schema()
        self.env_example = REPO_ROOT / ".env.example"
        self.env_out = self.base / ".env"
        self.state_out = self.base / "runtime" / "installer-state.json"
        self.data_dir = self.base / "data"
        self.media_dir = self.base / "media"
        self.data_dir.mkdir()
        (self.data_dir / "media").mkdir()
        self.media_dir.mkdir()
        (self.data_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
        (self.media_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
        self.secret = "SYNTH_DOCTOR_TOKEN_NEVER_PRINT_54321"

        self.srv = HTTPServer(("127.0.0.1", 0), _LocalHealthHandler)
        self.port = int(self.srv.server_address[1])
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def _install_clean(self, *, profiles: list[str] | None = None, add_secret: bool = False) -> dict:
        cfg = ic.default_config(self.schema)
        cfg["profiles"] = profiles or []
        cfg["base"]["config_dir"] = str(self.base / "cfg")
        cfg["base"]["data_root"] = str(self.data_dir)
        cfg["base"]["media_dir"] = str(self.media_dir)
        cfg["base"]["transcode_dir"] = str(self.base / "transcode")
        cfg["base"]["backup_dir"] = str(self.base / "backup")
        cfg["base"]["mount_guard_require_separate_device"] = False
        cfg["host_actions"]["prepare_directories"] = False
        res = ic.apply_plan(
            cfg, self.schema,
            env_example=self.env_example, env_output=self.env_out, state_output=self.state_out,
            dry_run=False, confirm_risky=bool(profiles and "tools" in profiles), run_host_setup=False,
        )
        self.assertTrue(res["applied"])
        lines = self.env_out.read_text(encoding="utf-8").splitlines()
        lines.append(f"JELLYFIN_PORT={self.port}")
        if add_secret:
            lines.append(f"CODE_SERVER_PASSWORD={self.secret}")
        self.env_out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return cfg

    def test_parse_compose_ps_json_ndjson_and_array(self) -> None:
        ndjson = '{"Service":"jellyfin","State":"running","Health":"healthy"}\nmalformed\n{"Service":"recyclarr","State":"exited","ExitCode":0}\n'
        arr = '[{"Service":"jellyfin","State":"running"}]'
        self.assertEqual(len(doctor.parse_compose_ps_json(ndjson)), 2)
        self.assertEqual(len(doctor.parse_compose_ps_json(arr)), 1)
        self.assertEqual(doctor.parse_compose_ps_json(""), [])

    def test_not_installed_and_unknown_docker_unavailable_read_only(self) -> None:
        rep_none = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            which=lambda _n: None,
        )
        self.assertEqual(rep_none["install_state"], "not_installed")
        self.assertEqual(rep_none["exit_code"], doctor.EXIT_UNKNOWN)
        self.assertFalse(self.env_out.exists())
        self.assertFalse(ic.recovery_path_for(self.state_out).exists())

        self._install_clean()
        snap_before = _snapshot_tree(self.base)
        rep_unk = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            runner=lambda *_a, **_k: _fake_cp(1, "", "Cannot connect to Docker daemon"),
            which=lambda _n: "/usr/bin/docker",
        )
        self.assertEqual(rep_unk["install_state"], "unknown")
        self.assertEqual(rep_unk["exit_code"], doctor.EXIT_UNKNOWN)
        self.assertEqual(snap_before, _snapshot_tree(self.base))

    def test_healthy_oneshot_allowed_no_port_conflict_and_secret_presence_only(self) -> None:
        self._install_clean(profiles=["quality-profiles", "tools"], add_secret=True)
        dummy_rec_key = "r" * 64
        self.env_out.write_text(
            self.env_out.read_text(encoding="utf-8") + f"\nRECYCLARR_API_KEY={dummy_rec_key}\n",
            encoding="utf-8",
        )
        calls: list[list[str]] = []

        def fake_runner(argv, **_kw):
            calls.append(list(argv))
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, "")
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(1, "", "Error response from daemon: network not found")
            if "ps" in argv:
                return _fake_cp(0, "\n".join([
                    json.dumps({"Service": "jellyfin", "State": "running", "Health": "healthy"}),
                    json.dumps({"Service": "recyclarr", "State": "exited", "ExitCode": 0}),
                    json.dumps({"Service": "code-server", "State": "running", "Health": ""}),
                ]))
            return _fake_cp(0, "27.0.0")

        _LocalHealthHandler.status_map = {"/health": 200}
        snap_before = _snapshot_tree(self.base)
        rep = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            runner=fake_runner, which=lambda _n: "/usr/bin/docker",
        )
        self.assertEqual(rep["install_state"], "healthy", rep)
        self.assertEqual(rep["exit_code"], doctor.EXIT_HEALTHY)
        self.assertEqual(rep["secret_presence"].get("CODE_SERVER_PASSWORD"), "present")
        self.assertEqual(rep["secret_presence"].get("RECYCLARR_API_KEY"), "present")
        self.assertNotIn(self.secret, json.dumps(rep))
        self.assertNotIn(dummy_rec_key, json.dumps(rep))
        # Doctor never invokes mutating docker compose commands
        for argv in calls:
            for forbidden in ("up", "down", "rm", "pull", "prune", "restart", "stop"):
                self.assertNotIn(forbidden, argv)
        self.assertEqual(snap_before, _snapshot_tree(self.base))

    def test_unhealthy_missing_mount_and_service_and_de_en_json_parity(self) -> None:
        self._install_clean(profiles=["media-management"])
        (self.media_dir / ".mount_ok").unlink()

        def fake_runner(argv, **_kw):
            if "ps" in argv:
                return _fake_cp(0, json.dumps({"Service": "jellyfin", "State": "running", "Health": "unhealthy"}))
            return _fake_cp(0, "27.0.0")

        _LocalHealthHandler.status_map = {"/health": 503}
        rep = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            runner=fake_runner, which=lambda _n: "/usr/bin/docker",
        )
        self.assertEqual(rep["install_state"], "unhealthy")
        self.assertEqual(rep["exit_code"], doctor.EXIT_UNHEALTHY)
        self.assertTrue(any("mount" in i.lower() or "canary" in i.lower() for i in rep["issues"]))
        self.assertTrue(any("radarr" in i.lower() for i in rep["issues"]))

        # CLI --doctor --json parity between EN and DE + localized DE human output
        with mock.patch.object(doctor, "run_doctor", return_value=rep):
            buf_en, buf_de, buf_de_txt = io.StringIO(), io.StringIO(), io.StringIO()
            with mock.patch("sys.stdout", buf_en):
                rc_en = install_cli.main([
                    "--doctor", "--json", "--lang", "en",
                    "--env-output", str(self.env_out), "--state-file", str(self.state_out),
                ])
            with mock.patch("sys.stdout", buf_de):
                rc_de = install_cli.main([
                    "--doctor", "--json", "--lang", "de",
                    "--env-output", str(self.env_out), "--state-file", str(self.state_out),
                ])
            with mock.patch("sys.stdout", buf_de_txt):
                rc_txt = install_cli.main([
                    "--doctor", "--lang", "de",
                    "--env-output", str(self.env_out), "--state-file", str(self.state_out),
                ])
        self.assertEqual(rc_en, doctor.EXIT_UNHEALTHY)
        self.assertEqual(rc_de, doctor.EXIT_UNHEALTHY)
        self.assertEqual(rc_txt, doctor.EXIT_UNHEALTHY)
        self.assertEqual(json.loads(buf_en.getvalue()), json.loads(buf_de.getvalue()))
        self.assertIn("Installationszustand:", buf_de_txt.getvalue())
        self.assertIn("Sichere manuelle nächste Schritte:", buf_de_txt.getvalue())

    def test_parse_mem_limit_mib_and_recyclarr_legacy_warning(self) -> None:
        self.assertAlmostEqual(doctor._parse_mem_limit_mib("128m"), 128.0)
        self.assertAlmostEqual(doctor._parse_mem_limit_mib("128M"), 128.0)
        self.assertAlmostEqual(doctor._parse_mem_limit_mib("128MiB"), 128.0)
        self.assertAlmostEqual(doctor._parse_mem_limit_mib("134217728"), 128.0)
        self.assertAlmostEqual(doctor._parse_mem_limit_mib("131072k"), 128.0)
        self.assertAlmostEqual(doctor._parse_mem_limit_mib("0.25g"), 256.0)
        self.assertAlmostEqual(doctor._parse_mem_limit_mib("384m"), 384.0)
        self.assertEqual(doctor._parse_mem_limit_mib("0"), 0.0)
        for bad in ("", "invalid", "-128m", "NaNm", "inf", "128x"):
            self.assertIsNone(doctor._parse_mem_limit_mib(bad))

        self._install_clean(profiles=["quality-profiles"])
        dummy_rec_key = "r" * 64
        base_env = self.env_out.read_text(encoding="utf-8") + f"\nRECYCLARR_API_KEY={dummy_rec_key}\n"

        def fake_runner(argv, **_kw):
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, "")
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(1, "", "Error response from daemon: network not found")
            if "ps" in argv:
                return _fake_cp(0, "\n".join([
                    json.dumps({"Service": "jellyfin", "State": "running", "Health": "healthy"}),
                    json.dumps({"Service": "recyclarr", "State": "running", "Health": "healthy"}),
                ]))
            return _fake_cp(0, "27.0.0")

        _LocalHealthHandler.status_map = {"/health": 200}

        # Legacy 128m and tight 256m emit advisory DE/EN warning without mutating .env or failing health
        for val in ("128m", "256m"):
            env_text = base_env + f"RECYCLARR_MEM_LIMIT={val}\n"
            self.env_out.write_text(env_text, encoding="utf-8")
            rep = doctor.run_doctor(
                schema=self.schema, env_example=self.env_example,
                env_output=self.env_out, state_output=self.state_out,
                runner=fake_runner, which=lambda _n: "/usr/bin/docker",
            )
            self.assertEqual(rep["install_state"], "healthy", rep)
            self.assertEqual(rep["exit_code"], doctor.EXIT_HEALTHY)
            self.assertEqual(self.env_out.read_text(encoding="utf-8"), env_text)
            mem_warns = [w for w in rep["warnings"] if "RECYCLARR_MEM_LIMIT" in w]
            self.assertEqual(len(mem_warns), 1, rep["warnings"])
            self.assertIn(val, mem_warns[0])
            self.assertNotIn(dummy_rec_key, json.dumps(rep))

            with mock.patch.object(doctor, "run_doctor", return_value=rep):
                buf_en_j, buf_de_j, buf_de_h = io.StringIO(), io.StringIO(), io.StringIO()
                with mock.patch("sys.stdout", buf_en_j):
                    install_cli.main(["--doctor", "--json", "--lang", "en", "--env-output", str(self.env_out), "--state-file", str(self.state_out)])
                with mock.patch("sys.stdout", buf_de_j):
                    install_cli.main(["--doctor", "--json", "--lang", "de", "--env-output", str(self.env_out), "--state-file", str(self.state_out)])
                with mock.patch("sys.stdout", buf_de_h):
                    install_cli.main(["--doctor", "--lang", "de", "--env-output", str(self.env_out), "--state-file", str(self.state_out)])
            self.assertEqual(json.loads(buf_en_j.getvalue()), json.loads(buf_de_j.getvalue()))
            self.assertIn(f"RECYCLARR_MEM_LIMIT ist auf {val} gesetzt (Empfehlung: >=384m).", buf_de_h.getvalue())

        # 384m, 512m, 0 (unlimited), and unparseable values produce zero low-memory warnings
        for val in ("384m", "512m", "0", "bogus"):
            self.env_out.write_text(base_env + f"RECYCLARR_MEM_LIMIT={val}\n", encoding="utf-8")
            rep = doctor.run_doctor(
                schema=self.schema, env_example=self.env_example,
                env_output=self.env_out, state_output=self.state_out,
                runner=fake_runner, which=lambda _n: "/usr/bin/docker",
            )
            self.assertEqual(rep["install_state"], "healthy", rep)
            self.assertFalse(any("RECYCLARR_MEM_LIMIT" in w for w in rep["warnings"]), f"unexpected warning for {val}: {rep['warnings']}")

        # Inactive quality-profiles emits zero RECYCLARR_MEM_LIMIT warning even at 128m
        self.env_out.unlink()
        self.state_out.unlink()
        rec_p = ic.recovery_path_for(self.state_out)
        if rec_p.exists():
            rec_p.unlink()
        self._install_clean(profiles=[])
        self.env_out.write_text(self.env_out.read_text(encoding="utf-8") + "\nRECYCLARR_MEM_LIMIT=128m\n", encoding="utf-8")
        rep_no_qp = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            runner=fake_runner, which=lambda _n: "/usr/bin/docker",
        )
        self.assertFalse(any("RECYCLARR_MEM_LIMIT" in w for w in rep_no_qp["warnings"]))

    def test_legacy_state_without_recovery_journal_is_compatible(self) -> None:
        cfg = self._install_clean()
        ic.recovery_path_for(self.state_out).unlink()
        self.assertEqual(ic.load_config_file(self.state_out, self.schema)["base"]["data_root"], cfg["base"]["data_root"])

        def fake_runner(argv, **_kw):
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, "")
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(1, "", "Error response from daemon: network not found")
            if "ps" in argv:
                return _fake_cp(0, json.dumps({"Service": "jellyfin", "State": "running", "Health": "healthy"}))
            return _fake_cp(0, "27.0.0")

        _LocalHealthHandler.status_map = {"/health": 200}
        rep = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            runner=fake_runner, which=lambda _n: "/usr/bin/docker",
        )
        self.assertEqual(rep["install_state"], "healthy")
        self.assertFalse(rep["recovery"]["exists"])

    def test_http_probe_semantics_and_rootless_warning(self) -> None:
        # No service uses bare "/" HTML probe anymore
        for svc, (_pk, _port, path, _expect) in doctor.LOCAL_HTTP_PROBES.items():
            self.assertNotEqual(path, "/", f"Service {svc} must not use bare '/' probe")

        # Strict response validation rejects HTML 200 / error payloads
        self.assertFalse(doctor._evaluate_probe_response(200, "text/html", "<html>login</html>", None, "json")[0])
        self.assertFalse(doctor._evaluate_probe_response(200, "application/json", '{"status":"error"}', None, "json")[0])
        self.assertFalse(doctor._evaluate_probe_response(200, "application/json", '{"code":500}', None, "json")[0])
        self.assertTrue(doctor._evaluate_probe_response(200, "application/json", '{"status":"OK"}', None, "json")[0])
        self.assertTrue(doctor._evaluate_probe_response(200, "application/json", '{"version":"5.2.0"}', None, "json")[0])
        self.assertTrue(doctor._evaluate_probe_response(200, "application/json", '{"code":200,"message":"API is healthy."}', None, "json")[0])
        self.assertFalse(doctor._evaluate_probe_response(200, "text/html", "<!doctype html>", None, "text_health")[0])
        self.assertTrue(doctor._evaluate_probe_response(200, "text/plain", "Healthy", None, "text_health")[0])
        self.assertFalse(doctor._evaluate_probe_response(200, "text/html", "<!doctype html>", None, "empty_or_text")[0])
        self.assertTrue(doctor._evaluate_probe_response(200, "text/plain", "", None, "empty_or_text")[0])

        # Rootless Docker warning surfaces read-only without blocking or mutating files
        self._install_clean(profiles=["media-management"])
        (self.media_dir / "movies").mkdir(exist_ok=True)
        (self.media_dir / "movies").chmod(0o775)
        def rl_runner(argv, **_kw):
            if any("SecurityOptions" in a for a in argv):
                return _fake_cp(0, '["name=seccomp","name=rootless"]')
            if "ps" in argv:
                return _fake_cp(0, json.dumps({"Service": "jellyfin", "State": "running", "Health": "healthy"}))
            return _fake_cp(0, "29.10.2")

        _LocalHealthHandler.status_map = {"/health": 200}
        rep = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            runner=rl_runner, which=lambda _n: "/usr/bin/docker",
        )
        self.assertTrue(any("rootless" in w.lower() for w in rep["warnings"]), rep["warnings"])

    def test_doctor_port_env_scoping_and_invalid_port_fail_closed(self) -> None:
        self._install_clean(profiles=["media-management"])
        # Append custom RADARR_PORT in .env while injecting a different shell-only override:
        # Doctor MUST probe the .env port (no unintended shell widening) and reject invalid .env ports.
        self.env_out.write_text(
            self.env_out.read_text(encoding="utf-8") + "\nRADARR_PORT=25778\nSONARR_PORT=22989\n",
            encoding="utf-8",
        )
        seen_urls: list[str] = []

        class _CapHttp:
            def request_raw(self, _method, url, **_kw):
                seen_urls.append(url)
                if "/health" in url:
                    return 200, "text/plain", "Healthy", None
                return 200, "application/json", '{"status":"OK"}', None

            def request(self, _method, url, **_kw):
                seen_urls.append(url)
                return 200, {}, None

        def ok_runner(argv, **_kw):
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, "")
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(1, "", "Error response from daemon: network not found")
            if "ps" in argv and "--format" in argv:
                return _fake_cp(
                    0,
                    json.dumps([
                        {"Service": "jellyfin", "State": "running", "Health": "healthy"},
                        {"Service": "radarr", "State": "running", "Health": "healthy"},
                        {"Service": "sonarr", "State": "running", "Health": "healthy"},
                        {"Service": "bazarr", "State": "running", "Health": "healthy"},
                    ]),
                )
            return _fake_cp(0, "")

        with mock.patch.dict(os.environ, {"RADARR_PORT": "17777"}, clear=False):
            rep = doctor.run_doctor(
                schema=self.schema, env_example=self.env_example,
                env_output=self.env_out, state_output=self.state_out,
                runner=ok_runner, which=lambda _n: "/usr/bin/docker",
                http_client=_CapHttp(),
            )
        self.assertTrue(any(":25778/ping" in u for u in seen_urls), seen_urls)
        self.assertTrue(any(":22989/ping" in u for u in seen_urls), seen_urls)
        self.assertFalse(any(":17777/" in u for u in seen_urls), seen_urls)
        self.assertEqual(rep["install_state"], "healthy", rep["issues"])

        # Invalid port in .env must produce an explicit issue instead of silently falling back to 7878
        seen_urls.clear()
        self.env_out.write_text(
            self.env_out.read_text(encoding="utf-8").replace("RADARR_PORT=25778", "RADARR_PORT=invalid"),
            encoding="utf-8",
        )
        rep_bad = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            runner=ok_runner, which=lambda _n: "/usr/bin/docker",
            http_client=_CapHttp(),
        )
        self.assertFalse(any(":7878/ping" in u for u in seen_urls), seen_urls)
        self.assertTrue(any("RADARR_PORT" in i for i in rep_bad["issues"]), rep_bad["issues"])

    def test_check_start_readiness_detects_fixed_name_collisions(self) -> None:
        self._install_clean(profiles=["monitoring"])
        cfg = ic.load_config_file(self.state_out, self.schema)
        plan = ic.build_plan(cfg, self.schema, env_example=self.env_example, env_output=self.env_out, state_output=self.state_out, dry_run=True)

        repo_dir = Path(self.tmp.name)
        (repo_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

        def colliding_runner(argv, **_kw):
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, json.dumps({"Names": "jellyfin", "Labels": "com.docker.compose.project=other-stack"}))
            if argv[:3] == ["docker", "network", "inspect"] and "media-net" in argv:
                return _fake_cp(0, json.dumps({"com.docker.compose.project": "other-stack"}))
            if argv[:3] == ["docker", "network", "inspect"] and "socket-proxy-net" in argv:
                return _fake_cp(0, json.dumps({"com.docker.compose.project": "my-stack"}))
            return _fake_cp(0, "")

        # Collision with different project fails closed
        self.env_out.write_text(self.env_out.read_text(encoding="utf-8") + "\nCOMPOSE_PROJECT_NAME=my-stack\n", encoding="utf-8")
        res = ic.check_start_readiness(plan, env_output=self.env_out, repo_root=repo_dir, runner=colliding_runner, which=lambda _n: "/usr/bin/docker")
        self.assertFalse(res["ready"])
        self.assertTrue(any("jellyfin" in b and "other-stack" in b for b in res["blockers"]), res["blockers"])
        self.assertTrue(any("media-net" in b and "other-stack" in b for b in res["blockers"]), res["blockers"])
        self.assertFalse(any("socket-proxy-net" in b for b in res["blockers"]), res["blockers"])

        # Same project produces zero false-positive collisions
        def same_project_runner(argv, **_kw):
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, json.dumps({"Names": "jellyfin", "Labels": "com.docker.compose.project=my-stack"}))
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(0, json.dumps({"com.docker.compose.project": "my-stack"}))
            return _fake_cp(0, "")

        res_ok = ic.check_start_readiness(plan, env_output=self.env_out, repo_root=repo_dir, runner=same_project_runner, which=lambda _n: "/usr/bin/docker")
        self.assertFalse(any("collision" in b.lower() for b in res_ok["blockers"]), res_ok["blockers"])

        # Fail-closed on docker ps / network inspect errors, timeouts, and malformed output (zero stderr secret leak!)
        secret_stderr = "permission denied token=LEAK_DOCKER_ERR_999"
        for label, bad_runner in (
            (
                "ps_exit_1",
                lambda argv, **_kw: _fake_cp(1, "", secret_stderr) if argv[:3] == ["docker", "ps", "-a"] else (_fake_cp(1, "", "no such network") if argv[:3] == ["docker", "network", "inspect"] else _fake_cp(0, "")),
            ),
            (
                "ps_timeout",
                lambda argv, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 10)) if argv[:3] == ["docker", "ps", "-a"] else (_fake_cp(1, "", "no such network") if argv[:3] == ["docker", "network", "inspect"] else _fake_cp(0, "")),
            ),
            (
                "ps_invalid_json",
                lambda argv, **_kw: _fake_cp(0, "not-json\n") if argv[:3] == ["docker", "ps", "-a"] else (_fake_cp(1, "", "no such network") if argv[:3] == ["docker", "network", "inspect"] else _fake_cp(0, "")),
            ),
            (
                "net_exit_1",
                lambda argv, **_kw: _fake_cp(0, "") if argv[:3] == ["docker", "ps", "-a"] else (_fake_cp(1, "", secret_stderr) if argv[:3] == ["docker", "network", "inspect"] else _fake_cp(0, "")),
            ),
            (
                "net_timeout",
                lambda argv, **_kw: _fake_cp(0, "") if argv[:3] == ["docker", "ps", "-a"] else ((_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 10)) if argv[:3] == ["docker", "network", "inspect"] else _fake_cp(0, "")),
            ),
            (
                "net_invalid_stdout",
                lambda argv, **_kw: _fake_cp(0, "") if argv[:3] == ["docker", "ps", "-a"] else (_fake_cp(0, "27.0.0\n") if argv[:3] == ["docker", "network", "inspect"] else _fake_cp(0, "")),
            ),
        ):
            r_err = ic.check_start_readiness(plan, env_output=self.env_out, repo_root=repo_dir, runner=bad_runner, which=lambda _n: "/usr/bin/docker")
            self.assertFalse(r_err["ready"], f"{label} must fail closed")
            self.assertTrue(any("unable to verify" in b.lower() for b in r_err["blockers"]), (label, r_err["blockers"]))
            self.assertNotIn("LEAK_DOCKER_ERR_999", "\n".join(r_err["blockers"]), label)

        # Clean host where networks simply do not exist yet ("no such network") passes cleanly
        def clean_runner(argv, **_kw):
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, "")
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(1, "", "Error response from daemon: network media-net not found")
            return _fake_cp(0, "")

        r_clean = ic.check_start_readiness(plan, env_output=self.env_out, repo_root=repo_dir, runner=clean_runner, which=lambda _n: "/usr/bin/docker")
        self.assertFalse(any("collision" in b.lower() or "unable to verify" in b.lower() for b in r_clean["blockers"]), r_clean["blockers"])

    def test_doctor_and_readiness_detect_active_host_port_conflicts_only(self) -> None:
        self._install_clean(profiles=["media-management"])
        # Active collision RADARR_PORT=SONARR_PORT=18989 fails closed with zero HTTP probes to 18989
        self.env_out.write_text(
            self.env_out.read_text(encoding="utf-8") + "\nRADARR_PORT=18989\nSONARR_PORT=18989\nPROWLARR_PORT=18989\n",
            encoding="utf-8",
        )
        seen_urls: list[str] = []

        class _CapHttp:
            def request_raw(self, _method, url, **_kw):
                seen_urls.append(url)
                return (200, "text/plain", "Healthy", None) if "/health" in url else (200, "application/json", '{"status":"OK"}', None)

            def request(self, _method, url, **_kw):
                seen_urls.append(url)
                return 200, {}, None

        def ok_runner(argv, **_kw):
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, "")
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(1, "", "Error response from daemon: no such network")
            if "ps" in argv and "--format" in argv:
                return _fake_cp(0, json.dumps([
                    {"Service": "jellyfin", "State": "running", "Health": "healthy"},
                    {"Service": "radarr", "State": "running", "Health": "healthy"},
                    {"Service": "sonarr", "State": "running", "Health": "healthy"},
                    {"Service": "bazarr", "State": "running", "Health": "healthy"},
                ]))
            return _fake_cp(0, "")

        rep = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            runner=ok_runner, which=lambda _n: "/usr/bin/docker",
            http_client=_CapHttp(),
        )
        self.assertEqual(rep["install_state"], "unhealthy")
        self.assertEqual(rep["exit_code"], doctor.EXIT_UNHEALTHY)
        conflict_hits = [i for i in rep["issues"] if "18989" in i and "radarr" in i and "sonarr" in i]
        self.assertEqual(len(conflict_hits), 1, rep["issues"])
        # Inactive profile prowlarr (usenet not enabled) must NOT appear in conflict message
        self.assertFalse(any("prowlarr" in i for i in rep["issues"]), rep["issues"])
        self.assertFalse(any(":18989/" in u for u in seen_urls), seen_urls)

        # Resolve conflict by changing SONARR_PORT; inactive PROWLARR_PORT matching RADARR_PORT=18989 must PASS!
        seen_urls.clear()
        self.env_out.write_text(
            self.env_out.read_text(encoding="utf-8").replace("SONARR_PORT=18989", "SONARR_PORT=22989"),
            encoding="utf-8",
        )
        rep_ok = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            runner=ok_runner, which=lambda _n: "/usr/bin/docker",
            http_client=_CapHttp(),
        )
        self.assertEqual(rep_ok["install_state"], "healthy", rep_ok["issues"])
        self.assertTrue(any(":18989/ping" in u for u in seen_urls), seen_urls)
        self.assertTrue(any(":22989/ping" in u for u in seen_urls), seen_urls)

    def test_quality_profiles_recyclarr_api_key_validation_and_presence(self) -> None:
        self._install_clean(profiles=["quality-profiles"])
        cfg = ic.load_config_file(self.state_out, self.schema)
        plan = ic.build_plan(cfg, self.schema, env_example=self.env_example, env_output=self.env_out, state_output=self.state_out, dry_run=True)

        def ok_runner(argv, **_kw):
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(1, "", "Error response from daemon: no such network")
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, "")
            return _fake_cp(0, "")

        # Missing both RECYCLARR_API_KEY and RECYCLARR_API_KEY_FILE fails closed
        r_miss = ic.check_start_readiness(plan, env_output=self.env_out, repo_root=ic.REPO_ROOT, runner=ok_runner, which=lambda _n: "/usr/bin/docker")
        self.assertFalse(r_miss["ready"])
        self.assertTrue(any("RECYCLARR_API_KEY" in b for b in r_miss["blockers"]), r_miss["blockers"])
        d_miss = doctor.run_doctor(schema=self.schema, env_example=self.env_example, env_output=self.env_out, state_output=self.state_out, runner=ok_runner, which=lambda _n: "/usr/bin/docker")
        self.assertEqual(d_miss["secret_presence"].get("RECYCLARR_API_KEY"), "missing")

        # Too-short key fails closed WITHOUT echoing the value
        short_dummy = "too-short-dummy-123"
        orig_env = self.env_out.read_text(encoding="utf-8")
        self.env_out.write_text(orig_env + f"\nRECYCLARR_API_KEY={short_dummy}\n", encoding="utf-8")
        r_short = ic.check_start_readiness(plan, env_output=self.env_out, repo_root=ic.REPO_ROOT, runner=ok_runner, which=lambda _n: "/usr/bin/docker")
        self.assertFalse(r_short["ready"])
        self.assertTrue(any("at least 32 characters" in b for b in r_short["blockers"]), r_short["blockers"])
        self.assertNotIn(short_dummy, json.dumps(r_short))

        # Valid 32+ char key passes readiness without echoing value
        valid_dummy = "a" * 64
        self.env_out.write_text(orig_env + f"\nRECYCLARR_API_KEY={valid_dummy}\n", encoding="utf-8")
        r_ok = ic.check_start_readiness(plan, env_output=self.env_out, repo_root=ic.REPO_ROOT, runner=ok_runner, which=lambda _n: "/usr/bin/docker")
        self.assertFalse(any("RECYCLARR_API_KEY" in b for b in r_ok["blockers"]), r_ok["blockers"])
        self.assertNotIn(valid_dummy, json.dumps(r_ok))
        d_ok = doctor.run_doctor(schema=self.schema, env_example=self.env_example, env_output=self.env_out, state_output=self.state_out, runner=ok_runner, which=lambda _n: "/usr/bin/docker")
        self.assertEqual(d_ok["secret_presence"].get("RECYCLARR_API_KEY"), "present")
        self.assertNotIn(valid_dummy, json.dumps(d_ok))

        # RECYCLARR_API_KEY_FILE alone also satisfies readiness and doctor presence
        self.env_out.write_text(orig_env + "\nRECYCLARR_API_KEY_FILE=/config/api_key\n", encoding="utf-8")
        r_file = ic.check_start_readiness(plan, env_output=self.env_out, repo_root=ic.REPO_ROOT, runner=ok_runner, which=lambda _n: "/usr/bin/docker")
        self.assertFalse(any("RECYCLARR_API_KEY" in b for b in r_file["blockers"]), r_file["blockers"])

    def test_subprocess_stderr_never_leaks_secrets_across_all_output_paths(self) -> None:
        from toolkit import installer_i18n as i18n
        import web_panel

        cfg = self._install_clean()
        plan = ic.build_plan(
            cfg, self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out, dry_run=True,
        )
        # Purely synthetic markers covering prefixed env vars, unknown secret names, tskey, and broken interpolation
        markers = (
            "SYNTH_JF_KEY_AAA111",
            "SYNTH_CUSTOM_UNKNOWN_BBB222",
            "tskey-auth-SYNTH_CCC333",
            "SYNTH_BAD_INTERP$DDD444",
            "SYNTH_UP_STDERR_EEE555",
            "SYNTH_PS_STDERR_FFF666",
            "SYNTH_SETUP_STDERR_GGG777",
        )
        cfg_stderr = (
            'invalid interpolation format for services.x.environment.JELLYFIN_API_KEY: '
            '"JELLYFIN_API_KEY=SYNTH_JF_KEY_AAA111 CUSTOM_PRIVATE=SYNTH_CUSTOM_UNKNOWN_BBB222 '
            'TS_AUTHKEY=tskey-auth-SYNTH_CCC333 bad=SYNTH_BAD_INTERP$DDD444"'
        )
        up_stderr = "Error response from daemon: port is already allocated; env CUSTOM_PRIVATE=SYNTH_UP_STDERR_EEE555"
        ps_stderr = "permission denied while trying to connect; CUSTOM_PRIVATE=SYNTH_PS_STDERR_FFF666"
        setup_stderr = "permission denied creating dir; CUSTOM_PRIVATE=SYNTH_SETUP_STDERR_GGG777"

        def _assert_clean(blob: str, label: str) -> None:
            for m in markers:
                self.assertNotIn(m, blob, f"{label} leaked synthetic marker {m!r}: {blob}")

        # 1) check_start_readiness (docker compose config --quiet)
        def cfg_fail_runner(argv, **_kw):
            if "config" in argv and "--quiet" in argv:
                return _fake_cp(1, stderr=cfg_stderr)
            return _fake_cp(0, "27.0.0\n")

        rdy = ic.check_start_readiness(plan, env_output=self.env_out, repo_root=REPO_ROOT, runner=cfg_fail_runner, which=lambda _n: "/usr/bin/docker")
        self.assertFalse(rdy["ready"])
        _assert_clean(json.dumps(rdy), "check_start_readiness")
        self.assertTrue(any("variable interpolation error (exit 1)" in b for b in rdy["blockers"]), rdy["blockers"])
        de_blk = i18n.localize_message(rdy["blockers"][0], "de", schema=self.schema)
        self.assertIn("Variablen-Interpolationsfehler", de_blk)
        _assert_clean(de_blk, "check_start_readiness_de")

        # 2) run_doctor + install.py --doctor --json / --lang de (covers alerts #9, #10, #11)
        def doctor_fail_runner(argv, **_kw):
            if "config" in argv and "--quiet" in argv:
                return _fake_cp(1, stderr=cfg_stderr)
            if argv[:2] == ["docker", "compose"] and "ps" in argv and "--format" in argv:
                return _fake_cp(1, stderr=ps_stderr)
            return _fake_cp(0, "27.0.0\n")

        doc_rep = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            repo_root=REPO_ROOT, runner=doctor_fail_runner, which=lambda _n: "/usr/bin/docker",
        )
        _assert_clean(json.dumps(doc_rep), "doctor_json")
        self.assertTrue(any("variable interpolation error" in b for b in doc_rep["readiness_blockers"]), doc_rep["readiness_blockers"])
        self.assertTrue(any("variable interpolation error" in i for i in doc_rep["issues"]), doc_rep["issues"])
        self.assertTrue(any("permission denied" in w for w in doc_rep["warnings"]), doc_rep["warnings"])

        # Non-int/bool returncode injection cannot echo secrets or bool strings
        bad_rc_ps = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            repo_root=REPO_ROOT,
            runner=lambda argv, **_kw: _fake_cp("SECRET_RC_999", stderr=ps_stderr) if (argv[:2] == ["docker", "compose"] and "ps" in argv and "--format" in argv) else _fake_cp(0, "27.0.0\n"),
            which=lambda _n: "/usr/bin/docker",
        )
        self.assertNotIn("SECRET_RC_999", json.dumps(bad_rc_ps))
        self.assertTrue(any("exit unknown" in w for w in bad_rc_ps["warnings"]), bad_rc_ps["warnings"])

        # Separate doctor run where compose config succeeds and only docker compose ps fails -> warning carries fixed diag only
        def doctor_ps_only_runner(argv, **_kw):
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, "")
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(1, stderr="Error response from daemon: no such network")
            if "ps" in argv and "--format" in argv:
                return _fake_cp(1, stderr=ps_stderr)
            return _fake_cp(0, "27.0.0\n")

        doc_ps = doctor.run_doctor(
            schema=self.schema, env_example=self.env_example,
            env_output=self.env_out, state_output=self.state_out,
            repo_root=REPO_ROOT, runner=doctor_ps_only_runner, which=lambda _n: "/usr/bin/docker",
        )
        _assert_clean(json.dumps(doc_ps), "doctor_ps_only_json")
        self.assertTrue(any("permission denied" in w for w in doc_ps["warnings"]), doc_ps["warnings"])
        self.assertEqual(doc_ps["install_state"], "unknown")

        # CLI print paths (EN/DE + JSON) for doctor genuinely intercept run_doctor's runner
        for cli_args, expected_phrase in (
            (["--doctor", "--json", "--env-output", str(self.env_out), "--state-file", str(self.state_out)], "variable interpolation error"),
            (["--doctor", "--lang", "de", "--env-output", str(self.env_out), "--state-file", str(self.state_out)], "Variablen-Interpolationsfehler"),
        ):
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with mock.patch("toolkit.installer_doctor.subprocess.run", side_effect=doctor_fail_runner), \
                 mock.patch("toolkit.installer_doctor.shutil.which", return_value="/usr/bin/docker"), \
                 mock.patch("toolkit.installer_core.shutil.which", return_value="/usr/bin/docker"), \
                 mock.patch("sys.stdout", out_buf), \
                 mock.patch("sys.stderr", err_buf):
                rc = install_cli.main(cli_args)
            self.assertNotEqual(rc, 0)
            combined_cli = out_buf.getvalue() + "\n" + err_buf.getvalue()
            _assert_clean(combined_cli, f"cli {cli_args}")
            self.assertIn(expected_phrase, combined_cli)

        # Bool returncode on start_stack is sanitized to None / 'exit unknown'
        s_bool = ic.start_stack(
            plan, env_output=self.env_out, repo_root=REPO_ROOT, dry_run=False, start_requested=True,
            runner=lambda argv, **_kw: _fake_cp(True, stderr=up_stderr) if ("up" in argv and "-d" in argv) else (_fake_cp(1, stderr="no such network") if argv[:3] == ["docker", "network", "inspect"] else (_fake_cp(0, "") if argv[:3] == ["docker", "ps", "-a"] else _fake_cp(0, "27.0.0\n"))),
            which=lambda _n: "/usr/bin/docker",
        )
        self.assertIsNone(s_bool["exit_code"])
        self.assertIn("exit unknown", s_bool["error"])
        _assert_clean(json.dumps(s_bool), "start_stack_bool_rc")

        # 3) start_stack: docker compose up non-zero stderr AND TimeoutExpired carrying secret stderr
        def up_fail_runner(argv, **_kw):
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, "")
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(1, stderr="Error response from daemon: no such network")
            if "up" in argv and "-d" in argv:
                return _fake_cp(1, stderr=up_stderr)
            return _fake_cp(0, "27.0.0\n")

        s_fail = ic.start_stack(plan, env_output=self.env_out, repo_root=REPO_ROOT, dry_run=False, start_requested=True, runner=up_fail_runner, which=lambda _n: "/usr/bin/docker")
        self.assertFalse(s_fail["started"])
        _assert_clean(json.dumps(s_fail), "start_stack_up_fail")
        self.assertIn("port already in use", s_fail["error"])
        self.assertIn("Port bereits belegt", i18n.localize_message(s_fail["error"], "de", schema=self.schema))

        def up_timeout_runner(argv, **_kw):
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, "")
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(1, stderr="Error response from daemon: no such network")
            if "up" in argv and "-d" in argv:
                raise subprocess.TimeoutExpired(cmd=["docker", "SYNTH_UP_STDERR_EEE555"], timeout=180, stderr=up_stderr)
            return _fake_cp(0, "27.0.0\n")

        s_to = ic.start_stack(plan, env_output=self.env_out, repo_root=REPO_ROOT, dry_run=False, start_requested=True, runner=up_timeout_runner, which=lambda _n: "/usr/bin/docker")
        self.assertFalse(s_to["started"])
        _assert_clean(json.dumps(s_to), "start_stack_timeout")
        self.assertEqual(s_to["error"], "Failed to start stack: TimeoutExpired")

        # 4) apply_plan: setup_host.sh non-zero stderr AND TimeoutExpired (no raw stdout/stderr leaked)
        cfg_setup = json.loads(json.dumps(cfg))
        cfg_setup["host_actions"]["prepare_directories"] = True
        fake_repo = self.base / "fake_repo"
        (fake_repo / "scripts").mkdir(parents=True)
        (fake_repo / "scripts" / "setup_host.sh").write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
        (fake_repo / "docker-compose.yml").write_bytes((REPO_ROOT / "docker-compose.yml").read_bytes())
        (fake_repo / ".env.example").write_bytes((REPO_ROOT / ".env.example").read_bytes())
        state_setup = self.base / "runtime" / "setup-state.json"
        env_setup = self.base / "setup.env"
        with mock.patch("toolkit.installer_core.subprocess.run", return_value=_fake_cp(1, stderr=setup_stderr)):
            r_setup = ic.apply_plan(
                cfg_setup, self.schema, env_example=fake_repo / ".env.example",
                env_output=env_setup, state_output=state_setup, repo_root=fake_repo,
                dry_run=False, run_host_setup=True,
            )
        self.assertFalse(r_setup["applied"])
        _assert_clean(json.dumps(r_setup), "apply_plan_setup_fail")
        self.assertIn("permission denied", r_setup["error"])
        self.assertIn("Zugriff verweigert", i18n.localize_message(r_setup["error"], "de", schema=self.schema))

        state_to = self.base / "runtime" / "setup-to-state.json"
        env_to = self.base / "setup-to.env"
        with mock.patch("toolkit.installer_core.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["bash", "SYNTH_SETUP_STDERR_GGG777"], timeout=60, stderr=setup_stderr)):
            r_setup_to = ic.apply_plan(
                cfg_setup, self.schema, env_example=fake_repo / ".env.example",
                env_output=env_to, state_output=state_to, repo_root=fake_repo,
                dry_run=False, run_host_setup=True,
            )
        self.assertFalse(r_setup_to["applied"])
        _assert_clean(json.dumps(r_setup_to), "apply_plan_setup_timeout")
        self.assertIn("TimeoutExpired", r_setup_to["error"])

        # 5) Web Panel /api/start/prepare and /api/start responses carry fixed diagnostics only
        import http.client
        auth_root = self.base / "wp_auth"
        (auth_root / "config").mkdir(parents=True)
        (auth_root / "data" / "media").mkdir(parents=True)
        (auth_root / "media").mkdir(parents=True)
        (auth_root / "transcode").mkdir(parents=True)
        (auth_root / "backups").mkdir(parents=True)
        (auth_root / "data" / ".mount_ok").write_text("ok\n", encoding="utf-8")
        (auth_root / "media" / ".mount_ok").write_text("ok\n", encoding="utf-8")
        wp_repo = self.base / "wp_repo"
        (wp_repo / "compose").mkdir(parents=True)
        (wp_repo / "docker-compose.yml").write_bytes((REPO_ROOT / "docker-compose.yml").read_bytes())
        (wp_repo / ".env.example").write_bytes((REPO_ROOT / ".env.example").read_bytes())
        wp_env = wp_repo / ".env"
        wp_state = auth_root / "installer-state.json"
        wp_tok = "synth-wp-token-bp120-012345"
        wp_mode = {"fail": "cfg"}

        def wp_runner(argv, **_kw):
            if "config" in argv and "--quiet" in argv and wp_mode["fail"] == "cfg":
                return _fake_cp(1, stderr=cfg_stderr)
            if argv[:3] == ["docker", "ps", "-a"]:
                return _fake_cp(0, "")
            if argv[:3] == ["docker", "network", "inspect"]:
                return _fake_cp(1, stderr="Error response from daemon: no such network")
            if "up" in argv and "-d" in argv:
                return _fake_cp(1, stderr=up_stderr)
            return _fake_cp(0, "27.0.0\n")

        pstate = web_panel.PanelState(
            auth_token=wp_tok, repo_root=wp_repo, env_status_path=wp_env,
            state_output_path=wp_state, authorized_data_root=auth_root,
            enable_apply=True, runner=wp_runner, which=lambda _n: "/usr/bin/docker",
        )
        srv = web_panel.create_server("127.0.0.1", 0, pstate)
        wp_port = int(srv.server_address[1])
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def _wp(method: str, path: str, body: dict, hdrs: dict[str, str]):
                conn = http.client.HTTPConnection("127.0.0.1", wp_port, timeout=5)
                h = {"Host": f"127.0.0.1:{wp_port}", "Content-Type": "application/json", **hdrs}
                conn.request(method, path, body=json.dumps(body).encode("utf-8"), headers=h)
                r = conn.getresponse()
                data = r.read().decode("utf-8")
                rh = {k.lower(): v for k, v in r.getheaders()}
                conn.close()
                return r.status, rh, data

            origin_h = {"Origin": f"http://127.0.0.1:{wp_port}", "Sec-Fetch-Site": "same-origin"}
            st_l, h_l, d_l = _wp("POST", "/api/auth/login", {"token": wp_tok}, origin_h)
            self.assertEqual(st_l, 200)
            sess_h = {**origin_h, "Cookie": h_l["set-cookie"].split(";", 1)[0], "X-CSRF-Token": json.loads(d_l)["csrf_token"]}
            wp_cfg = ic.default_config(self.schema)
            wp_cfg["base"]["config_dir"] = str(auth_root / "config")
            wp_cfg["base"]["data_root"] = str(auth_root / "data")
            wp_cfg["base"]["media_dir"] = str(auth_root / "media")
            wp_cfg["base"]["transcode_dir"] = str(auth_root / "transcode")
            wp_cfg["base"]["backup_dir"] = str(auth_root / "backups")
            wp_cfg["base"]["mount_guard_require_separate_device"] = False
            _, _, p_app = _wp("POST", "/api/apply/prepare", {"config": wp_cfg}, sess_h)
            pa = json.loads(p_app)
            st_a, _, _ = _wp("POST", "/api/apply", {"config": wp_cfg, "nonce": pa["nonce"], "plan_sha256": pa["plan_sha256"], "confirm_apply": True}, sess_h)
            self.assertEqual(st_a, 200)

            st_sp, _, d_sp = _wp("POST", "/api/start/prepare", {"config": wp_cfg}, sess_h)
            self.assertEqual(st_sp, 200)
            _assert_clean(d_sp, "web_panel_start_prepare")
            self.assertIn("Variablen-Interpolationsfehler", d_sp)

            wp_mode["fail"] = "up"
            st_sp2, _, d_sp2 = _wp("POST", "/api/start/prepare", {"config": wp_cfg}, sess_h)
            self.assertEqual(st_sp2, 200)
            sp2 = json.loads(d_sp2)
            self.assertTrue(sp2["ready"])
            st_st, _, d_st = _wp("POST", "/api/start", {"config": wp_cfg, "nonce": sp2["nonce"], "plan_sha256": sp2["plan_sha256"], "confirm_start": True}, sess_h)
            self.assertEqual(st_st, 409)
            _assert_clean(d_st, "web_panel_start_up_fail")
            self.assertIn("port already in use", d_st)
        finally:
            srv.shutdown()
            srv.server_close()

        # 6) Positive unit check for classifier fallback & categories (never echoes input)
        self.assertEqual(
            ic.classify_subprocess_failure("opaque CUSTOM_PRIVATE=SYNTH_UNKNOWN_ZZZ999", returncode=42),
            "exit 42; run the command locally to inspect details",
        )
        self.assertEqual(
            ic.classify_subprocess_failure("yaml: unmarshal errors: SYNTH_JF_KEY_AAA111"),
            "YAML syntax error",
        )
        self.assertEqual(
            ic.classify_subprocess_failure("pull access denied for SYNTH_CUSTOM_UNKNOWN_BBB222"),
            "image registry error",
        )
        self.assertEqual(
            ic.classify_subprocess_failure("cannot connect to the docker daemon"),
            "Docker daemon unreachable",
        )
        self.assertEqual(
            ic.classify_subprocess_failure("Cannot connect to Docker daemon"),
            "Docker daemon unreachable",
        )
        self.assertEqual(
            ic.classify_subprocess_failure("network foo not found"),
            "network error",
        )


if __name__ == "__main__":
    unittest.main()
