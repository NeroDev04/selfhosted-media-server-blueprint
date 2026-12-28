"""Isolated unit & integration tests for scripts/update_stack.py (Roadmap #5)."""

from __future__ import annotations

import fcntl
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import container_update_report as cur  # noqa: E402
import update_stack  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402

DIG_A = "sha256:" + "a" * 64
DIG_B = "sha256:" + "b" * 64
DIG_C = "sha256:" + "c" * 64
IMG_A_ID = "sha256:" + "1" * 64
IMG_B_ID = "sha256:" + "2" * 64


class _FakeCp:
    def __init__(self, rc: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


class _FakeHttp:
    def __init__(self, routes: dict[str, tuple[int | None, str, str | None]]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def request_raw(self, method: str, url: str, headers=None, timeout=5.0, allow_redirects=False, disable_proxy=True):
        self.calls.append(url)
        assert allow_redirects is False
        assert disable_proxy is True
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                st, body, err = resp
                return st, "application/json", body, err
        return 404, "application/json", "{}", None


def _make_fake_backup_archive(backup_dir: Path, *, include_sqlite: bool = True) -> tuple[bool, str, str, int, str]:
    backup_dir.mkdir(parents=True, exist_ok=True)
    arc = backup_dir / "mediaserver_configs_test.tar.gz"
    with tarfile.open(arc, "w:gz") as tf:
        comp_b = b"services:\n  jellyfin:\n    image: x\n"
        ti = tarfile.TarInfo("docker-compose.yml")
        ti.size = len(comp_b)
        tf.addfile(ti, io.BytesIO(comp_b))
        if include_sqlite:
            db_b = b"SQLite format 3\x00test"
            td = tarfile.TarInfo("sqlite_snapshots/config/jellyfin/data/jellyfin.db")
            td.size = len(db_b)
            tf.addfile(td, io.BytesIO(db_b))
    os.chmod(arc, 0o600)
    ok, sha, cnt, err = update_stack.verify_backup_archive(arc, min_sqlite_dbs=1 if include_sqlite else 0)
    return ok, str(arc), sha, cnt, err


def _setup_workspace(root: Path, *, env_extra: str = "", state_incomplete: bool = False) -> dict[str, Path]:
    (root / "runtime" / "config" / "jellyfin").mkdir(parents=True)
    (root / "runtime" / "data").mkdir(parents=True)
    (root / "runtime" / "media").mkdir(parents=True)
    (root / "runtime" / "backups").mkdir(parents=True)
    (root / "runtime" / "data" / ".mount_ok").write_text("ok\n", encoding="utf-8")
    (root / "runtime" / "media" / ".mount_ok").write_text("ok\n", encoding="utf-8")
    compose = root / "docker-compose.yml"
    compose.write_text(
        "services:\n"
        "  jellyfin:\n"
        "    image: ${JELLYFIN_IMAGE:-lscr.io/linuxserver/jellyfin:12.4ubu2604-ls65}\n"
        "  radarr:\n"
        "    image: ${RADARR_IMAGE:-lscr.io/linuxserver/radarr:7.1.2.11103-ls332}\n"
        "  media-sync:\n"
        "    image: ${MEDIA_SYNC_IMAGE:-local/media-sync-blueprint:1.0.0}\n"
        "  code-server:\n"
        "    image: ${CODE_SERVER_IMAGE:-lscr.io/linuxserver/code-server:4.151.0-ls386}\n",
        encoding="utf-8",
    )
    env = root / ".env"
    env.write_text(
        "BIND_ADDRESS=127.0.0.1\n"
        "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false\n"
        "JELLYFIN_API_KEY=SYNTH_JF_KEY_999\n"
        "RADARR_API_KEY=SYNTH_RAD_KEY_888\n"
        "JELLYFIN_IMAGE=lscr.io/linuxserver/jellyfin:12.4ubu2604-ls65\n"
        "RADARR_IMAGE=lscr.io/linuxserver/radarr:7.1.2.11103-ls332\n"
        + env_extra,
        encoding="utf-8",
    )
    os.chmod(env, 0o600)
    state = root / "runtime" / "installer-state.json"
    schema = ic.load_schema()
    cfg = ic.default_config(schema)
    cfg["profiles"] = ["media-management"]
    state.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.chmod(state, 0o600)
    (root / "scripts" / "toolkit").mkdir(parents=True)
    (root / "scripts" / "toolkit" / "installer_schema.json").write_bytes(
        (REPO_ROOT / "scripts" / "toolkit" / "installer_schema.json").read_bytes()
    )
    (root / ".env.example").write_bytes((REPO_ROOT / ".env.example").read_bytes())
    (root / "host" / "maintenance").mkdir(parents=True)
    (root / "host" / "maintenance" / "container-policy.example.json").write_bytes(
        (REPO_ROOT / "host" / "maintenance" / "container-policy.example.json").read_bytes()
    )
    if state_incomplete:
        rec = ic.recovery_path_for(state)
        rec.write_text(json.dumps({"install_in_progress": True, "phase": "env_written"}), encoding="utf-8")
        os.chmod(rec, 0o600)
    return {"env": env, "state": state, "compose": compose, "backups": root / "runtime" / "backups"}


class UpdateStackUnitTests(unittest.TestCase):
    def test_candidate_validation_rejects_latest_downgrade_repo_swap_missing_digest_and_policies(self) -> None:
        # Missing immutable digest
        r_nodig = update_stack.evaluate_service_candidate(
            service="jellyfin",
            env_var="JELLYFIN_IMAGE",
            current_image="lscr.io/linuxserver/jellyfin:12.4ubu2604-ls65",
            target_ref="lscr.io/linuxserver/jellyfin:12.5ubu2604-ls66",
            current_repo_digests=[],
            policy_entry={"policy": "notify_only", "reason": "DB migration"},
        )
        self.assertEqual(r_nodig["action"], "blocked")
        self.assertTrue(any("digest" in b for b in r_nodig["blockers"]))

        # Floating :latest tag even with digest
        r_lat = update_stack.evaluate_service_candidate(
            service="jellyfin",
            env_var="JELLYFIN_IMAGE",
            current_image="lscr.io/linuxserver/jellyfin:12.4ubu2604-ls65",
            target_ref=f"lscr.io/linuxserver/jellyfin:latest@{DIG_B}",
            current_repo_digests=[],
            policy_entry={"policy": "notify_only"},
        )
        self.assertEqual(r_lat["action"], "blocked")

        # Downgrade refused
        r_down = update_stack.evaluate_service_candidate(
            service="radarr",
            env_var="RADARR_IMAGE",
            current_image="lscr.io/linuxserver/radarr:7.1.2.11103-ls332",
            target_ref=f"lscr.io/linuxserver/radarr:7.0.1.10000-ls300@{DIG_B}",
            current_repo_digests=[],
            policy_entry={"policy": "notify_only"},
        )
        self.assertEqual(r_down["action"], "blocked")
        self.assertTrue(any("downgrade" in b for b in r_down["blockers"]))

        # Repo substitution refused
        r_swap = update_stack.evaluate_service_candidate(
            service="radarr",
            env_var="RADARR_IMAGE",
            current_image="lscr.io/linuxserver/radarr:7.1.2.11103-ls332",
            target_ref=f"evil.example/linuxserver/radarr:7.2.0.11200-ls333@{DIG_B}",
            current_repo_digests=[],
            policy_entry={"policy": "notify_only"},
        )
        self.assertEqual(r_swap["action"], "blocked")
        self.assertTrue(any("repository" in b for b in r_swap["blockers"]))

        # local_build and tools_stopped excluded
        r_lb = update_stack.evaluate_service_candidate(
            service="media-sync",
            env_var="MEDIA_SYNC_IMAGE",
            current_image="local/media-sync-blueprint:1.0.0",
            target_ref=f"local/media-sync-blueprint:1.0.1@{DIG_B}",
            current_repo_digests=[],
            policy_entry={"policy": "local_build"},
        )
        self.assertEqual(r_lb["action"], "blocked")
        r_ts = update_stack.evaluate_service_candidate(
            service="code-server",
            env_var="CODE_SERVER_IMAGE",
            current_image="lscr.io/linuxserver/code-server:4.151.0-ls386",
            target_ref=f"lscr.io/linuxserver/code-server:4.152.0-ls387@{DIG_B}",
            current_repo_digests=[],
            policy_entry={"policy": "tools_stopped"},
        )
        self.assertEqual(r_ts["action"], "blocked")

        # Major upgrade flagged high + migration_risk
        r_maj = update_stack.evaluate_service_candidate(
            service="radarr",
            env_var="RADARR_IMAGE",
            current_image="lscr.io/linuxserver/radarr:7.1.2.11103-ls332",
            target_ref=f"lscr.io/linuxserver/radarr:8.0.0.12000-ls400@{DIG_B}",
            current_repo_digests=[],
            policy_entry={"policy": "notify_only"},
        )
        self.assertEqual(r_maj["action"], "update")
        self.assertEqual(r_maj["upgrade_kind"], "major")
        self.assertEqual(r_maj["risk_level"], "high")
        self.assertTrue(r_maj["migration_risk"])

        # Same tag + same RepoDigest => noop
        r_same = update_stack.evaluate_service_candidate(
            service="radarr",
            env_var="RADARR_IMAGE",
            current_image="lscr.io/linuxserver/radarr:7.1.2.11103-ls332",
            target_ref=f"lscr.io/linuxserver/radarr:7.1.2.11103-ls332@{DIG_A}",
            current_repo_digests=[f"lscr.io/linuxserver/radarr@{DIG_A}"],
            policy_entry={"policy": "notify_only"},
        )
        self.assertEqual(r_same["action"], "noop")
        self.assertEqual(r_same["upgrade_kind"], "up_to_date")

        # Digest-only service (autoheal) change allowed cleanly
        r_dig = update_stack.evaluate_service_candidate(
            service="autoheal",
            env_var="AUTOHEAL_IMAGE",
            current_image=f"willfarrell/autoheal@{DIG_A}",
            target_ref=f"willfarrell/autoheal@{DIG_B}",
            current_repo_digests=[f"willfarrell/autoheal@{DIG_A}"],
            policy_entry={"policy": "notify_only", "reason": "Digest-pinned"},
        )
        self.assertEqual(r_dig["action"], "update")
        self.assertEqual(r_dig["upgrade_kind"], "digest_change")

    def test_dry_run_no_mutation_and_fail_closed_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _setup_workspace(root)
            orig_env = paths["env"].read_bytes()
            calls: list[list[str]] = []

            def fake_runner(argv, **kwargs):
                calls.append(list(argv))
                if "ps" in argv:
                    return _FakeCp(0, json.dumps([
                        {"Service": "jellyfin", "ID": "cid-jf-1", "State": "running", "Health": "healthy"},
                        {"Service": "radarr", "ID": "cid-rad-1", "State": "running", "Health": "healthy"},
                    ]))
                if argv[:2] == ["docker", "inspect"]:
                    img = IMG_A_ID if "cid-jf-1" in argv else IMG_A_ID
                    return _FakeCp(0, json.dumps([{"Image": img, "Config": {"Healthcheck": {"Test": ["CMD"]}}}]))
                if argv[:3] == ["docker", "image", "inspect"]:
                    return _FakeCp(0, json.dumps([{
                        "Id": IMG_A_ID,
                        "Os": "linux",
                        "Architecture": "amd64",
                        "RepoDigests": [f"lscr.io/linuxserver/radarr@{DIG_A}"],
                    }]))
                raise AssertionError(f"Dry-run must not execute mutating command: {argv}")

            http_idle = _FakeHttp({
                "http://127.0.0.1:8096/Sessions": (200, "[]", None),
                "http://127.0.0.1:7878/api/v3/queue": (200, json.dumps({"totalRecords": 0}), None),
            })
            target_rad = f"lscr.io/linuxserver/radarr:7.1.3.11104-ls333@{DIG_B}"
            plan = update_stack.build_update_plan(
                repo_root=root,
                services=["radarr"],
                target_args=[f"radarr={target_rad}"],
                runner=fake_runner,
                which=lambda _: "/usr/bin/docker",
                http_client=http_idle,
                preflight_fn=lambda e, c: cur.PreflightResult(ok=True, reasons=[]),
            )
            self.assertTrue(plan["ready_to_apply"], plan)
            self.assertEqual(paths["env"].read_bytes(), orig_env)
            self.assertFalse(update_stack.update_journal_path_for(paths["state"]).exists())
            self.assertFalse(ic.lock_path_for(paths["state"]).exists())
            self.assertNotIn("SYNTH_JF_KEY_999", json.dumps(plan))
            self.assertNotIn("SYNTH_RAD_KEY_888", json.dumps(plan))
            self.assertFalse(any(c[:2] == ["docker", "pull"] or "up" in c for c in calls))

            # Active stream blocks update (fail-closed)
            http_busy = _FakeHttp({
                "http://127.0.0.1:8096/Sessions": (200, json.dumps([{"NowPlayingItem": {"Id": "1"}}]), None),
                "http://127.0.0.1:7878/api/v3/queue": (200, json.dumps({"totalRecords": 2}), None),
            })
            plan_busy = update_stack.build_update_plan(
                repo_root=root,
                services=["radarr"],
                target_args=[f"radarr={target_rad}"],
                runner=fake_runner,
                which=lambda _: "/usr/bin/docker",
                http_client=http_busy,
                preflight_fn=lambda e, c: cur.PreflightResult(ok=True, reasons=[]),
            )
            self.assertFalse(plan_busy["ready_to_apply"])
            self.assertTrue(any("playback stream" in b for b in plan_busy["blockers"]))
            self.assertTrue(any("download/import" in b for b in plan_busy["blockers"]))

            # Incomplete recovery journal blocks update
            rec = ic.recovery_path_for(paths["state"])
            rec.write_text(json.dumps({"install_in_progress": True, "phase": "env_written"}), encoding="utf-8")
            plan_inc = update_stack.build_update_plan(
                repo_root=root,
                services=["radarr"],
                target_args=[f"radarr={target_rad}"],
                runner=fake_runner,
                which=lambda _: "/usr/bin/docker",
                http_client=http_idle,
                preflight_fn=lambda e, c: cur.PreflightResult(ok=True, reasons=[]),
            )
            self.assertFalse(plan_inc["ready_to_apply"])
            self.assertTrue(any("install_in_progress" in b for b in plan_inc["blockers"]))
            rec.unlink()

            # Symlinked .env refused
            real_env = root / ".env.real"
            paths["env"].rename(real_env)
            paths["env"].symlink_to(real_env)
            plan_sym = update_stack.build_update_plan(
                repo_root=root,
                services=["radarr"],
                target_args=[f"radarr={target_rad}"],
                runner=fake_runner,
                which=lambda _: "/usr/bin/docker",
                http_client=http_idle,
                preflight_fn=lambda e, c: cur.PreflightResult(ok=True, reasons=[]),
            )
            self.assertFalse(plan_sym["ready_to_apply"])
            self.assertTrue(any("symlink" in b.lower() for b in plan_sym["blockers"]))
            paths["env"].unlink()
            real_env.rename(paths["env"])

            # SABnzbd API key never leaked on HTTP failure
            sab_secret = "SAB_SUPER_SECRET_777"
            _, sab_blk = update_stack.check_active_streams_and_imports(
                {"BIND_ADDRESS": "127.0.0.1", "SABNZBD_API_KEY": sab_secret},
                {"sabnzbd"},
                http_client=_FakeHttp({"http://127.0.0.1:8080/api": (None, "", f"connect failed apikey={sab_secret}")}),
            )
            self.assertTrue(sab_blk)
            self.assertNotIn(sab_secret, " ".join(sab_blk))

    def test_apply_drift_lock_backup_failure_major_gate_and_health_failure_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _setup_workspace(root)
            target_rad = f"lscr.io/linuxserver/radarr:7.1.3.11104-ls333@{DIG_B}"
            target_maj = f"lscr.io/linuxserver/radarr:8.0.0.12000-ls400@{DIG_C}"
            state_box = {"rad_img": IMG_A_ID, "rad_cid": "cid-rad-1", "rad_health": "healthy", "jf_cid": "cid-jf-1"}
            commands: list[list[str]] = []

            def fake_runner(argv, **kwargs):
                commands.append(list(argv))
                if "ps" in argv:
                    return _FakeCp(0, json.dumps([
                        {"Service": "jellyfin", "ID": state_box["jf_cid"], "State": "running", "Health": "healthy"},
                        {"Service": "radarr", "ID": state_box["rad_cid"], "State": "running", "Health": state_box["rad_health"]},
                    ]))
                if argv[:2] == ["docker", "inspect"]:
                    cid = argv[2]
                    img = state_box["rad_img"] if cid == state_box["rad_cid"] else IMG_A_ID
                    return _FakeCp(0, json.dumps([{"Image": img, "Config": {"Healthcheck": {"Test": ["CMD"]}}}]))
                if argv[:3] == ["docker", "image", "inspect"]:
                    ref = argv[3]
                    if ref == target_rad or ref == IMG_B_ID:
                        return _FakeCp(0, json.dumps([{"Id": IMG_B_ID, "Os": "linux", "Architecture": "amd64", "RepoDigests": [f"lscr.io/linuxserver/radarr@{DIG_B}"]}]))
                    return _FakeCp(0, json.dumps([{"Id": IMG_A_ID, "Os": "linux", "Architecture": "amd64", "RepoDigests": [f"lscr.io/linuxserver/radarr@{DIG_A}"]}]))
                if argv[:2] == ["docker", "pull"]:
                    return _FakeCp(0, "pulled")
                if "up" in argv:
                    self.assertIn("--no-deps", argv)
                    self.assertIn("--pull", argv)
                    self.assertIn("never", argv)
                    self.assertEqual(argv[-1], "radarr")
                    state_box["rad_cid"] = "cid-rad-2"
                    state_box["rad_img"] = IMG_B_ID
                    return _FakeCp(0, "recreated")
                return _FakeCp(1, "", f"unexpected cmd {argv}")

            http_ok = _FakeHttp({
                "http://127.0.0.1:8096/Sessions": (200, "[]", None),
                "http://127.0.0.1:7878/api/v3/queue": (200, json.dumps({"totalRecords": 0}), None),
                "http://127.0.0.1:7878/ping": (200, json.dumps({"status": "OK"}), None),
            })

            common = dict(
                repo_root=root,
                services=["radarr"],
                target_args=[f"radarr={target_rad}"],
                runner=fake_runner,
                which=lambda _: "/usr/bin/docker",
                http_client=http_ok,
                preflight_fn=lambda e, c: cur.PreflightResult(ok=True, reasons=[]),
            )
            plan = update_stack.build_update_plan(**common)
            self.assertTrue(plan["ready_to_apply"])

            # 1. Wrong confirm hash blocks apply
            bad_hash = update_stack.apply_update_plan(confirm_plan="0" * 64, **common)
            self.assertEqual(bad_hash["exit_code"], update_stack.EXIT_BLOCKED)

            # 2. Shared lock contention blocks apply
            lp = ic.lock_path_for(paths["state"])
            with lp.open("a+") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                res_lk = update_stack.apply_update_plan(confirm_plan=plan["plan_sha256"], **common)
                self.assertEqual(res_lk["exit_code"], update_stack.EXIT_BLOCKED)
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

            # 3. Backup failure aborts BEFORE any pull/.env mutation
            commands.clear()
            res_bk = update_stack.apply_update_plan(
                confirm_plan=plan["plan_sha256"],
                backup_fn=lambda p: (False, "", "", 0, "sqlite corrupt"),
                **common,
            )
            self.assertEqual(res_bk["exit_code"], update_stack.EXIT_FAILED)
            self.assertFalse(any(c[:2] == ["docker", "pull"] for c in commands))

            # 4. Major upgrade blocked without --allow-major
            maj_kwargs = {**common, "target_args": [f"radarr={target_maj}"]}
            plan_maj = update_stack.build_update_plan(**maj_kwargs)
            res_maj = update_stack.apply_update_plan(confirm_plan=plan_maj["plan_sha256"], allow_major=False, **maj_kwargs)
            self.assertEqual(res_maj["exit_code"], update_stack.EXIT_BLOCKED)

            # 5. Simulated post-update health failure stops immediately, keeps prev image, prints DE rollback
            state_box["rad_health"] = "unhealthy"
            # Wait — build_update_plan requires healthy BEFORE update, so switch health to unhealthy right when 'up' runs!
            state_box["rad_health"] = "healthy"
            orig_fake_runner = fake_runner

            def failing_up_runner(argv, **kwargs):
                out = orig_fake_runner(argv, **kwargs)
                if "up" in argv:
                    state_box["rad_health"] = "unhealthy"
                return out

            fail_kwargs = {**common, "runner": failing_up_runner}
            res_fail = update_stack.apply_update_plan(
                confirm_plan=plan["plan_sha256"],
                backup_fn=lambda p: _make_fake_backup_archive(paths["backups"]),
                health_timeout=5.0,
                poll_interval=0.05,
                lang="de",
                **fail_kwargs,
            )
            self.assertEqual(res_fail["exit_code"], update_stack.EXIT_FAILED)
            self.assertTrue(res_fail["previous_image_preserved"])
            self.assertEqual(res_fail["failed_service"], "radarr")
            self.assertTrue(any("DB-MIGRATIONS-HINWEIS" in s for s in res_fail["rollback_steps"]))
            self.assertTrue(any(f"RADARR_IMAGE=lscr.io/linuxserver/radarr:7.1.2.11103-ls332@{DIG_A}" in s for s in res_fail["rollback_steps"]))
            self.assertEqual(stat.S_IMODE(Path(res_fail["env_backup_path"]).stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(update_stack.update_journal_path_for(paths["state"]).stat().st_mode), 0o600)
            self.assertNotIn("SYNTH_JF_KEY_999", json.dumps(res_fail))
            self.assertNotIn("SYNTH_RAD_KEY_888", json.dumps(res_fail))

            # 6. Follow-up dry-run blocks until --ack-previous-failure is explicitly passed
            state_box["rad_health"] = "healthy"
            state_box["rad_cid"] = "cid-rad-1"
            state_box["rad_img"] = IMG_A_ID
            plan_after_fail = update_stack.build_update_plan(**common)
            self.assertFalse(plan_after_fail["ready_to_apply"])
            self.assertTrue(any("--ack-previous-failure" in b for b in plan_after_fail["blockers"]))

            # 7. DE human output & CLI non-interactive --apply without --yes refused
            human_de = update_stack._format_human_plan(plan, lang="de")
            self.assertIn("Kontrollierter Container-Update-Plan", human_de)
            self.assertIn("DRY-RUN", human_de)
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stdin.isatty", return_value=False):
                rc_noyes = update_stack.main([
                    "--project-dir", str(root),
                    "--services", "radarr",
                    "--target", f"radarr={target_rad}",
                    "--apply",
                    "--confirm-plan", plan["plan_sha256"],
                ])
            self.assertEqual(rc_noyes, update_stack.EXIT_BLOCKED)

    def test_diun_pending_and_sibling_recreate_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _setup_workspace(root)
            diun_file = root / "pending.jsonl"
            diun_file.write_text(
                json.dumps({"image": "lscr.io/linuxserver/radarr:7.1.3.11104-ls333", "digest": DIG_B, "status": "update"}) + "\n",
                encoding="utf-8",
            )
            state_box = {"rad_cid": "cid-rad-1", "rad_img": IMG_A_ID, "jf_cid": "cid-jf-1"}

            def runner_sibling_recreated(argv, **kwargs):
                if "ps" in argv:
                    return _FakeCp(0, json.dumps([
                        {"Service": "jellyfin", "ID": state_box["jf_cid"], "State": "running", "Health": "healthy"},
                        {"Service": "radarr", "ID": state_box["rad_cid"], "State": "running", "Health": "healthy"},
                    ]))
                if argv[:2] == ["docker", "inspect"]:
                    img = state_box["rad_img"] if argv[2] == state_box["rad_cid"] else IMG_A_ID
                    return _FakeCp(0, json.dumps([{"Image": img, "Config": {"Healthcheck": {"Test": ["CMD"]}}}]))
                if argv[:3] == ["docker", "image", "inspect"]:
                    ref = argv[3]
                    if DIG_B in ref or ref == IMG_B_ID:
                        return _FakeCp(0, json.dumps([{"Id": IMG_B_ID, "Os": "linux", "Architecture": "amd64", "RepoDigests": [f"lscr.io/linuxserver/radarr@{DIG_B}"]}]))
                    return _FakeCp(0, json.dumps([{"Id": IMG_A_ID, "Os": "linux", "Architecture": "amd64", "RepoDigests": [f"lscr.io/linuxserver/radarr@{DIG_A}"]}]))
                if argv[:2] == ["docker", "pull"]:
                    return _FakeCp(0, "pulled")
                if "up" in argv:
                    state_box["rad_cid"] = "cid-rad-2"
                    state_box["rad_img"] = IMG_B_ID
                    state_box["jf_cid"] = "cid-jf-recreated"  # Simulate unexpected sibling recreate!
                    return _FakeCp(0, "ok")
                return _FakeCp(1, "", "unexpected")

            http_ok = _FakeHttp({
                "http://127.0.0.1:8096/Sessions": (200, "[]", None),
                "http://127.0.0.1:7878/api/v3/queue": (200, json.dumps({"totalRecords": 0}), None),
                "http://127.0.0.1:7878/ping": (200, json.dumps({"status": "OK"}), None),
            })
            kwargs = dict(
                repo_root=root,
                services=["radarr"],
                diun_pending=diun_file,
                runner=runner_sibling_recreated,
                which=lambda _: "/usr/bin/docker",
                http_client=http_ok,
                preflight_fn=lambda e, c: cur.PreflightResult(ok=True, reasons=[]),
            )
            plan = update_stack.build_update_plan(**kwargs)
            self.assertTrue(plan["ready_to_apply"], plan)
            self.assertEqual(plan["services"][0]["target_digest"], DIG_B)

            res = update_stack.apply_update_plan(
                confirm_plan=plan["plan_sha256"],
                backup_fn=lambda p: _make_fake_backup_archive(paths["backups"]),
                health_timeout=5.0,
                poll_interval=0.05,
                **kwargs,
            )
            self.assertEqual(res["exit_code"], update_stack.EXIT_FAILED)
            self.assertIn("unexpected recreate of sibling service 'jellyfin'", res["error"])
            self.assertTrue(res["previous_image_preserved"])

    def test_sabnzbd_status_and_postproc_history_block_update_fail_closed(self) -> None:
        sab_secret = "SYNTH_SAB_SECRET_4242"
        env = {"BIND_ADDRESS": "127.0.0.1", "SABNZBD_API_KEY": sab_secret}

        # Non-idle queue status with 0 slots blocks update
        _, blk_status = update_stack.check_active_streams_and_imports(
            env,
            {"sabnzbd"},
            http_client=_FakeHttp({
                "http://127.0.0.1:8080/api?mode=queue": (200, json.dumps({"queue": {"status": "Downloading", "noofslots": 0, "slots": []}}), None),
            }),
        )
        self.assertTrue(any("queue status" in b for b in blk_status))

        # Active post-processing job in history blocks update even when queue is empty/Idle
        for pp_state in ("Extracting", "Repairing", "Moving"):
            _, blk_pp = update_stack.check_active_streams_and_imports(
                env,
                {"sabnzbd"},
                http_client=_FakeHttp({
                    "http://127.0.0.1:8080/api?mode=queue": (200, json.dumps({"queue": {"status": "Idle", "noofslots": 0, "slots": []}}), None),
                    "http://127.0.0.1:8080/api?mode=history": (200, json.dumps({"history": {"slots": [{"status": pp_state}]}}), None),
                }),
            )
            self.assertTrue(any("post-processing" in b for b in blk_pp), pp_state)

        # Unreadable/500 history fails closed without leaking secret
        _, blk_err = update_stack.check_active_streams_and_imports(
            env,
            {"sabnzbd"},
            http_client=_FakeHttp({
                "http://127.0.0.1:8080/api?mode=queue": (200, json.dumps({"queue": {"status": "Idle", "noofslots": 0, "slots": []}}), None),
                "http://127.0.0.1:8080/api?mode=history": (500, "", f"boom apikey={sab_secret}"),
            }),
        )
        self.assertTrue(any("history/post-processing check failed" in b for b in blk_err))
        self.assertNotIn(sab_secret, " ".join(blk_err))

        # Idle queue + Completed history passes cleanly
        checks_ok, blk_ok = update_stack.check_active_streams_and_imports(
            env,
            {"sabnzbd"},
            http_client=_FakeHttp({
                "http://127.0.0.1:8080/api?mode=queue": (200, json.dumps({"queue": {"status": "Idle", "noofslots": 0, "slots": []}}), None),
                "http://127.0.0.1:8080/api?mode=history": (200, json.dumps({"history": {"slots": [{"status": "Completed"}]}}), None),
            }),
        )
        self.assertEqual(blk_ok, [])
        self.assertEqual(checks_ok[0]["status"], "ok")

    def test_apply_handles_pull_timeout_and_sibling_ps_failure_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _setup_workspace(root)
            target_rad = f"lscr.io/linuxserver/radarr:7.1.3.11104-ls333@{DIG_B}"
            orig_env = paths["env"].read_bytes()
            state_box = {"rad_cid": "cid-rad-1", "rad_img": IMG_A_ID, "ps_calls": 0, "fail_pull": True, "fail_sibling_ps": False}

            def runner(argv, **kwargs):
                if "ps" in argv:
                    state_box["ps_calls"] += 1
                    if state_box["fail_sibling_ps"] and state_box["ps_calls"] >= 4:
                        return _FakeCp(1, "", "daemon error")
                    return _FakeCp(0, json.dumps([
                        {"Service": "jellyfin", "ID": "cid-jf-1", "State": "running", "Health": "healthy"},
                        {"Service": "radarr", "ID": state_box["rad_cid"], "State": "running", "Health": "healthy"},
                    ]))
                if argv[:2] == ["docker", "inspect"]:
                    img = state_box["rad_img"] if argv[2] == state_box["rad_cid"] else IMG_A_ID
                    return _FakeCp(0, json.dumps([{"Image": img, "Config": {"Healthcheck": {"Test": ["CMD"]}}}]))
                if argv[:3] == ["docker", "image", "inspect"]:
                    ref = argv[3]
                    if DIG_B in ref or ref == IMG_B_ID:
                        return _FakeCp(0, json.dumps([{"Id": IMG_B_ID, "Os": "linux", "Architecture": "amd64", "RepoDigests": [f"lscr.io/linuxserver/radarr@{DIG_B}"]}]))
                    return _FakeCp(0, json.dumps([{"Id": IMG_A_ID, "Os": "linux", "Architecture": "amd64", "RepoDigests": [f"lscr.io/linuxserver/radarr@{DIG_A}"]}]))
                if argv[:2] == ["docker", "pull"]:
                    if state_box["fail_pull"]:
                        raise subprocess.TimeoutExpired(cmd=argv, timeout=300)
                    return _FakeCp(0, "pulled")
                if "up" in argv:
                    state_box["rad_cid"] = "cid-rad-2"
                    state_box["rad_img"] = IMG_B_ID
                    return _FakeCp(0, "ok")
                return _FakeCp(1, "", "unexpected")

            http_ok = _FakeHttp({
                "http://127.0.0.1:8096/Sessions": (200, "[]", None),
                "http://127.0.0.1:7878/api/v3/queue": (200, json.dumps({"totalRecords": 0}), None),
                "http://127.0.0.1:7878/ping": (200, json.dumps({"status": "OK"}), None),
            })
            kwargs = dict(
                repo_root=root,
                services=["radarr"],
                target_args=[f"radarr={target_rad}"],
                runner=runner,
                which=lambda _: "/usr/bin/docker",
                http_client=http_ok,
                preflight_fn=lambda e, c: cur.PreflightResult(ok=True, reasons=[]),
            )
            plan = update_stack.build_update_plan(**kwargs)
            res_to = update_stack.apply_update_plan(
                confirm_plan=plan["plan_sha256"],
                backup_fn=lambda p: _make_fake_backup_archive(paths["backups"]),
                **kwargs,
            )
            self.assertEqual(res_to["exit_code"], update_stack.EXIT_FAILED)
            self.assertIn("TimeoutExpired", res_to["error"])
            self.assertEqual(paths["env"].read_bytes(), orig_env)
            j_obj = json.loads(update_stack.update_journal_path_for(paths["state"]).read_text(encoding="utf-8"))
            self.assertEqual(j_obj["status"], "failed")
            self.assertTrue(res_to["rollback_steps"])

            # Post-update sibling compose ps failure fails closed
            state_box.update({"fail_pull": False, "fail_sibling_ps": True, "ps_calls": 0, "rad_cid": "cid-rad-1", "rad_img": IMG_A_ID})
            kwargs_sib = {**kwargs, "ack_previous_failure": True}
            plan_sib = update_stack.build_update_plan(**kwargs_sib)
            res_sib = update_stack.apply_update_plan(
                confirm_plan=plan_sib["plan_sha256"],
                backup_fn=lambda p: _make_fake_backup_archive(paths["backups"]),
                health_timeout=5.0,
                poll_interval=0.05,
                **kwargs_sib,
            )
            self.assertEqual(res_sib["exit_code"], update_stack.EXIT_FAILED)
            self.assertIn("sibling check failed", res_sib["error"])
            self.assertTrue(res_sib["rollback_steps"])

    def test_apply_blocked_paths_expose_top_level_blockers_and_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _setup_workspace(root)
            target_rad = f"lscr.io/linuxserver/radarr:7.1.3.11104-ls333@{DIG_B}"
            target_maj = f"lscr.io/linuxserver/radarr:8.0.0.12000-ls400@{DIG_C}"
            http_ok = _FakeHttp({
                "http://127.0.0.1:8096/Sessions": (200, "[]", None),
                "http://127.0.0.1:7878/api/v3/queue": (200, json.dumps({"totalRecords": 0}), None),
            })

            def runner(argv, **_kw):
                if "ps" in argv:
                    return _FakeCp(0, json.dumps([
                        {"Service": "jellyfin", "ID": "cid-jf-1", "State": "running", "Health": "healthy"},
                        {"Service": "radarr", "ID": "cid-rad-1", "State": "running", "Health": "healthy"},
                    ]))
                if argv[:2] == ["docker", "inspect"]:
                    return _FakeCp(0, json.dumps([{"Image": IMG_A_ID, "Config": {"Healthcheck": {"Test": ["CMD"]}}}]))
                if argv[:3] == ["docker", "image", "inspect"]:
                    return _FakeCp(0, json.dumps([{"Id": IMG_A_ID, "Os": "linux", "Architecture": "amd64", "RepoDigests": [f"lscr.io/linuxserver/radarr@{DIG_A}"]}]))
                return _FakeCp(1, "", "unexpected")

            common = dict(
                repo_root=root,
                services=["radarr"],
                target_args=[f"radarr={target_rad}"],
                runner=runner,
                which=lambda _: "/usr/bin/docker",
                http_client=http_ok,
                preflight_fn=lambda e, c: cur.PreflightResult(ok=True, reasons=[]),
            )
            plan = update_stack.build_update_plan(**common)

            # 1. Missing --confirm-plan via CLI --json
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = update_stack.main(["--project-dir", str(root), "--services", "radarr", "--apply", "--json"])
            self.assertEqual(rc, update_stack.EXIT_BLOCKED)
            obj = json.loads(buf.getvalue())
            self.assertEqual(obj["status"], "blocked")
            self.assertTrue(obj["blockers"])
            self.assertEqual(obj["blocker_codes"], ["missing_confirm_plan"])

            # 2. Non-interactive missing --yes via CLI --json
            buf2 = io.StringIO()
            with mock.patch("sys.stdout", buf2), mock.patch("sys.stdin.isatty", return_value=False):
                rc2 = update_stack.main(["--project-dir", str(root), "--services", "radarr", "--apply", "--confirm-plan", "a" * 64, "--json"])
            self.assertEqual(rc2, update_stack.EXIT_BLOCKED)
            obj2 = json.loads(buf2.getvalue())
            self.assertTrue(obj2["blockers"])
            self.assertEqual(obj2["blocker_codes"], ["missing_yes_flag"])

            # 3. Invalid --confirm-plan
            r_inv = update_stack.apply_update_plan(confirm_plan="not-a-hash", **common)
            self.assertTrue(r_inv["blockers"])
            self.assertEqual(r_inv["blocker_codes"], ["invalid_confirm_plan"])

            # 4. Plan drift
            r_drift = update_stack.apply_update_plan(confirm_plan="0" * 64, **common)
            self.assertEqual(r_drift["status"], "blocked")
            self.assertTrue(r_drift["blockers"])
            self.assertIn("plan_drift", r_drift["blocker_codes"])
            self.assertIn("plan", r_drift)

            # 5. Symlinked lock file
            lp = ic.lock_path_for(paths["state"])
            lp.unlink(missing_ok=True)
            real_lk = root / "real.lock"
            real_lk.write_text("", encoding="utf-8")
            lp.symlink_to(real_lk)
            r_sym = update_stack.apply_update_plan(confirm_plan=plan["plan_sha256"], **common)
            self.assertEqual(r_sym["blocker_codes"], ["lock_symlink"])
            self.assertTrue(r_sym["blockers"])
            lp.unlink()

            # 6. Active stream guard blocker mirrors plan.blockers
            http_busy = _FakeHttp({
                "http://127.0.0.1:8096/Sessions": (200, json.dumps([{"NowPlayingItem": {"Id": "1"}}]), None),
                "http://127.0.0.1:7878/api/v3/queue": (200, json.dumps({"totalRecords": 0}), None),
            })
            busy_kwargs = {**common, "http_client": http_busy}
            busy_plan = update_stack.build_update_plan(**busy_kwargs)
            r_busy = update_stack.apply_update_plan(confirm_plan=busy_plan["plan_sha256"], **busy_kwargs)
            self.assertEqual(r_busy["blockers"], r_busy["plan"]["blockers"])
            self.assertIn("active_streams", r_busy["blocker_codes"])

            # 7. Previous failed journal blocker mirrors plan.blockers
            jpath = update_stack.update_journal_path_for(paths["state"])
            jpath.write_text(json.dumps({"status": "failed", "failed_service": "radarr"}), encoding="utf-8")
            prev_plan = update_stack.build_update_plan(**common)
            r_prev = update_stack.apply_update_plan(confirm_plan=prev_plan["plan_sha256"], **common)
            self.assertEqual(r_prev["blockers"], r_prev["plan"]["blockers"])
            self.assertIn("previous_update_failed", r_prev["blocker_codes"])
            jpath.unlink()

            # 8. Major upgrade without --allow-major
            maj_kwargs = {**common, "target_args": [f"radarr={target_maj}"]}
            maj_plan = update_stack.build_update_plan(**maj_kwargs)
            r_maj = update_stack.apply_update_plan(confirm_plan=maj_plan["plan_sha256"], allow_major=False, **maj_kwargs)
            self.assertTrue(r_maj["blockers"])
            self.assertEqual(r_maj["blocker_codes"], ["major_upgrade_requires_flag"])

    def test_lang_de_localizes_dynamic_blockers_errors_and_preserves_json_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _setup_workspace(root)
            target_rad = f"lscr.io/linuxserver/radarr:7.1.3.11104-ls333@{DIG_B}"
            http_busy = _FakeHttp({
                "http://127.0.0.1:8096/Sessions": (200, json.dumps([{"NowPlayingItem": {"Id": "1"}}]), None),
                "http://127.0.0.1:7878/api/v3/queue": (200, json.dumps({"totalRecords": 2}), None),
            })

            def runner(argv, **_kw):
                if "ps" in argv:
                    return _FakeCp(0, json.dumps([
                        {"Service": "jellyfin", "ID": "cid-jf-1", "State": "running", "Health": "healthy"},
                        {"Service": "radarr", "ID": "cid-rad-1", "State": "running", "Health": "unhealthy"},
                    ]))
                if argv[:2] == ["docker", "inspect"]:
                    return _FakeCp(0, json.dumps([{"Image": IMG_A_ID, "Config": {"Healthcheck": {"Test": ["CMD"]}}}]))
                if argv[:3] == ["docker", "image", "inspect"]:
                    return _FakeCp(0, json.dumps([{"Id": IMG_A_ID, "Os": "linux", "Architecture": "amd64", "RepoDigests": [f"lscr.io/linuxserver/radarr@{DIG_A}"]}]))
                return _FakeCp(1, "", "unexpected")

            plan = update_stack.build_update_plan(
                repo_root=root,
                services=["radarr"],
                target_args=[f"radarr={target_rad}"],
                runner=runner,
                which=lambda _: "/usr/bin/docker",
                http_client=http_busy,
                preflight_fn=lambda e, c: cur.PreflightResult(ok=True, reasons=[]),
            )
            # JSON output stays canonical English & identical regardless of --lang
            en_text = update_stack._format_human_plan(plan, lang="en")
            de_text = update_stack._format_human_plan(plan, lang="de")
            self.assertIn("active playback stream", en_text)
            self.assertIn("aktive Wiedergabesession", de_text)
            self.assertIn("Download-/Import-Eintrag", de_text)
            self.assertIn("muss vor dem Update healthy sein", de_text)
            self.assertIn("jellyfin", de_text)
            self.assertIn("radarr", de_text)

            # Raw third-party stderr is preserved verbatim inside localized wrapper
            res_pull = {
                "status": "failed",
                "error": "docker pull failed for radarr (exit 1): raw upstream error XYZ-123",
                "blockers": ["Another installer/update operation currently holds lock: /tmp/x.lock"],
            }
            apply_de = update_stack._format_human_apply(res_pull, lang="de")
            self.assertIn("Fehler: docker pull fehlgeschlagen für radarr (Exit 1): raw upstream error XYZ-123", apply_de)
            self.assertIn("Eine andere Installer-/Update-Aktion hält aktuell den Lock: /tmp/x.lock", apply_de)

            res_hc = {
                "status": "failed",
                "error": "post-update verification failed for radarr: container reported health=unhealthy",
            }
            hc_de = update_stack._format_human_apply(res_hc, lang="de")
            self.assertIn("Prüfung nach Update fehlgeschlagen für radarr: Container meldete health=unhealthy", hc_de)

            # CLI --lang en --json vs --lang de --json identical
            out_en = io.StringIO()
            out_de = io.StringIO()
            with mock.patch("sys.stdout", out_en):
                update_stack.main(["--project-dir", str(root), "--services", "radarr", "--apply", "--lang", "en", "--json"])
            with mock.patch("sys.stdout", out_de):
                update_stack.main(["--project-dir", str(root), "--services", "radarr", "--apply", "--lang", "de", "--json"])
            self.assertEqual(out_en.getvalue(), out_de.getvalue())

    def test_real_cli_subprocess_lock_contention_blocks_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _setup_workspace(root)
            orig_env = paths["env"].read_bytes()
            jpath = update_stack.update_journal_path_for(paths["state"])
            target_rad = f"lscr.io/linuxserver/radarr:7.1.3.11104-ls333@{DIG_B}"
            lp = ic.lock_path_for(paths["state"])
            lp.parent.mkdir(parents=True, exist_ok=True)
            cmd = [
                sys.executable,
                str(SCRIPTS / "update_stack.py"),
                "--project-dir", str(root),
                "--services", "radarr",
                "--target", f"radarr={target_rad}",
                "--apply",
                "--confirm-plan", "a" * 64,
                "--yes",
                "--json",
            ]

            # Hold real OS flock from a separate process context (parent process vs child CLI subprocess)
            with lp.open("a+") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                cp_locked = subprocess.run(cmd, text=True, capture_output=True, timeout=20)
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

            self.assertEqual(cp_locked.returncode, update_stack.EXIT_BLOCKED, cp_locked.stderr)
            locked_obj = json.loads(cp_locked.stdout)
            self.assertEqual(locked_obj["status"], "blocked")
            self.assertTrue(locked_obj["blockers"])
            self.assertEqual(locked_obj["blocker_codes"], ["lock_busy"])
            self.assertEqual(paths["env"].read_bytes(), orig_env)
            self.assertFalse(jpath.exists())
            self.assertEqual(list(paths["backups"].iterdir()), [])

            # After releasing lock, CLI is no longer blocked by lock_busy
            cp_free = subprocess.run(cmd, text=True, capture_output=True, timeout=20)
            self.assertEqual(cp_free.returncode, update_stack.EXIT_BLOCKED, cp_free.stderr)
            free_obj = json.loads(cp_free.stdout)
            self.assertNotIn("lock_busy", free_obj.get("blocker_codes", []))
            self.assertIn("plan_drift", free_obj.get("blocker_codes", []))
            self.assertEqual(paths["env"].read_bytes(), orig_env)
            self.assertFalse(jpath.exists())


if __name__ == "__main__":
    unittest.main()
