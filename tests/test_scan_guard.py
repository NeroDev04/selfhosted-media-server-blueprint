"""Isolated unit, mount-outage, fallback, flapping, restart, and doctor tests for scan_guard (Roadmap #6)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import media_sync  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402
from toolkit import installer_doctor as doctor  # noqa: E402
from toolkit.scan_guard import (  # noqa: E402
    STATUS_HEALTHY,
    STATUS_MANUAL_CONFIRM,
    STATUS_OUTAGE,
    STATUS_STABILIZING,
    compute_identity_hash,
    default_scan_guard_state,
    evaluate_scan_guard,
    summarize_scan_guard_for_doctor,
)
from toolkit.storage import StorageGuard  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402


class _FakeJellyfinTasks:
    def __init__(self, fail_get: bool = False, fail_post: bool = False) -> None:
        self.configured = True
        self.orig_triggers = [{"Type": "IntervalTrigger", "IntervalTicks": 432000000000}]
        self.triggers = list(self.orig_triggers)
        self.fail_get = fail_get
        self.fail_post = fail_post
        self.refresh_calls = 0
        self.post_calls: list[tuple[str, list]] = []

    def sessions(self):
        return []

    def items(self, item_types: str = "Movie,Series"):
        return []

    def users(self):
        return []

    def scheduled_tasks(self):
        if self.fail_get:
            return None
        return [{"Id": "task-ref-1", "Key": "RefreshLibrary", "Name": "Scan Media Library", "Triggers": list(self.triggers)}]

    def update_task_triggers(self, task_id: str, triggers: list):
        self.post_calls.append((task_id, list(triggers)))
        if self.fail_post:
            return False
        self.triggers = list(triggers)
        return True

    def trigger_refresh(self) -> bool:
        self.refresh_calls += 1
        return True


class ScanGuardTests(unittest.TestCase):
    def _make_dirs(self, root: Path) -> tuple[Path, Path, Path, Path]:
        data_d = root / "data"
        media_d = root / "media"
        dl_d = root / "downloads"
        state_d = root / "state"
        for d in (data_d, media_d, dl_d, state_d):
            d.mkdir(parents=True)
        (data_d / ".mount_ok").write_text("data-id-v1\n", encoding="utf-8")
        (media_d / ".mount_ok").write_text("media-id-v1\n", encoding="utf-8")
        return data_d, media_d, dl_d, state_d

    def test_outage_flapping_recovery_dedup_and_no_fallback_canary_creation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_d, media_d, dl_d, _state_d = self._make_dirs(root)
            guard = StorageGuard(
                data_dir=str(data_d),
                media_dir=str(media_d),
                require_separate_device=False,
            )
            st = default_scan_guard_state()
            jf = _FakeJellyfinTasks()

            # 1. Baseline healthy capture
            r0 = evaluate_scan_guard(
                guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)},
                required_stable_cycles=3, pause_jellyfin_task=True, jellyfin=jf, apply_actions=True, now=100.0,
            )
            self.assertEqual(r0["status"], STATUS_HEALTHY)
            self.assertFalse(r0["blocked"])
            self.assertEqual(r0["cards"], [])

            # 2. Simulate media mount outage (missing canary — never recreate it!)
            (media_d / ".mount_ok").unlink()
            r1 = evaluate_scan_guard(
                guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)},
                required_stable_cycles=3, pause_jellyfin_task=True, jellyfin=jf, apply_actions=True, now=110.0,
            )
            self.assertEqual(r1["status"], STATUS_OUTAGE)
            self.assertTrue(r1["blocked"])
            self.assertFalse((media_d / ".mount_ok").exists())
            self.assertEqual(len(r1["cards"]), 1)
            self.assertEqual(r1["cards"][0][1]["event_type"], "storage_outage")
            self.assertEqual(jf.triggers, [])
            self.assertTrue(r1["jellyfin_refresh_paused"])

            # Repeated outage cycle emits NO duplicate alert card
            r1b = evaluate_scan_guard(
                guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)},
                required_stable_cycles=3, pause_jellyfin_task=True, jellyfin=jf, apply_actions=True, now=120.0,
            )
            self.assertEqual(r1b["cards"], [])
            self.assertEqual(r1b["jellyfin_task_action"], "already_paused")

            # 3. Restore exact same canary (same inode & content hash via rename back? Save original inode!)
            # First test partial outage: restore media canary as new file -> identity mismatch triggers manual_confirm!
            (media_d / ".mount_ok").write_text("media-id-v1\n", encoding="utf-8")
            st_ino_changed = (media_d / ".mount_ok").stat().st_ino != st["baseline_identity"]["media_canary"]["ino"]
            if st_ino_changed:
                r_mm = evaluate_scan_guard(
                    guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)},
                    required_stable_cycles=3, pause_jellyfin_task=True, jellyfin=jf, apply_actions=True, now=130.0,
                )
                self.assertEqual(r_mm["status"], STATUS_MANUAL_CONFIRM)
                self.assertTrue(r_mm["blocked"])
                self.assertTrue(r_mm["pending_identity_confirm_hash"])
                # Confirm wrong hash stays blocked
                r_bad = evaluate_scan_guard(
                    guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)},
                    required_stable_cycles=3, confirm_identity_hash="0" * 64,
                    pause_jellyfin_task=True, jellyfin=jf, apply_actions=True, now=135.0,
                )
                self.assertEqual(r_bad["status"], STATUS_MANUAL_CONFIRM)
                # Confirm exact hash transitions to stabilizing (still blocked until 3 stable cycles!)
                r_ok_c = evaluate_scan_guard(
                    guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)},
                    required_stable_cycles=3, confirm_identity_hash=r_mm["pending_identity_confirm_hash"],
                    pause_jellyfin_task=True, jellyfin=jf, apply_actions=True, now=140.0,
                )
                self.assertEqual(r_ok_c["status"], STATUS_STABILIZING)
                self.assertTrue(r_ok_c["blocked"])

            # 4. Flapping test: 2 healthy -> 1 partial outage (downloads_dir missing) resets counter -> 3 healthy recovers!
            # Move dl_d aside for 1 cycle to simulate partial outage without losing inode
            dl_bak = root / "downloads_bak"
            if st["status"] != STATUS_STABILIZING:
                st["status"] = STATUS_OUTAGE
                st["consecutive_stable"] = 0
            r_s1 = evaluate_scan_guard(guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)}, required_stable_cycles=3, jellyfin=jf, apply_actions=True, now=150.0)
            self.assertEqual((r_s1["status"], r_s1["consecutive_stable"], r_s1["blocked"]), (STATUS_STABILIZING, 1, True))
            r_s2 = evaluate_scan_guard(guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)}, required_stable_cycles=3, jellyfin=jf, apply_actions=True, now=160.0)
            self.assertEqual((r_s2["status"], r_s2["consecutive_stable"], r_s2["blocked"]), (STATUS_STABILIZING, 2, True))
            dl_d.rename(dl_bak)
            r_flap = evaluate_scan_guard(guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)}, required_stable_cycles=3, jellyfin=jf, apply_actions=True, now=170.0)
            self.assertEqual((r_flap["status"], r_flap["consecutive_stable"], r_flap["blocked"]), (STATUS_OUTAGE, 0, True))
            dl_bak.rename(dl_d)

            # Reset counter -> 1, 2, 3 (fail Jellyfin restore on 3rd -> keeps backup & stays stabilizing!)
            evaluate_scan_guard(guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)}, required_stable_cycles=3, jellyfin=jf, apply_actions=True, now=180.0)
            evaluate_scan_guard(guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)}, required_stable_cycles=3, jellyfin=jf, apply_actions=True, now=190.0)
            jf.fail_post = True
            r_rf = evaluate_scan_guard(guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)}, required_stable_cycles=3, jellyfin=jf, apply_actions=True, now=200.0)
            self.assertEqual(r_rf["status"], STATUS_STABILIZING)
            self.assertTrue(r_rf["blocked"])
            self.assertIsNotNone(st["jellyfin_refresh_backup"])
            self.assertEqual(jf.triggers, [])

            # Now allow restore -> recovers cleanly, restores EXACT original triggers, emits ONE recovery card!
            jf.fail_post = False
            r_rec = evaluate_scan_guard(guard=guard, state=st, extra_paths={"downloads_dir": str(dl_d)}, required_stable_cycles=3, jellyfin=jf, apply_actions=True, now=210.0)
            self.assertEqual(r_rec["status"], STATUS_HEALTHY)
            self.assertFalse(r_rec["blocked"])
            self.assertEqual(jf.triggers, jf.orig_triggers)
            self.assertIsNone(st["jellyfin_refresh_backup"])
            self.assertEqual(len(r_rec["cards"]), 1)
            self.assertEqual(r_rec["cards"][0][1]["event_type"], "storage_recovered")

    def test_io_error_and_fallback_content_change_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_d, media_d, _dl_d, _state_d = self._make_dirs(root)
            guard = StorageGuard(data_dir=str(data_d), media_dir=str(media_d), require_separate_device=False)
            st = default_scan_guard_state()
            evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=2, now=10.0)

            # Fallback FS with modified canary content triggers manual_confirm_required
            (media_d / ".mount_ok").write_text("fallback-fs-marker\n", encoding="utf-8")
            r_fb = evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=2, now=20.0)
            self.assertEqual(r_fb["status"], STATUS_MANUAL_CONFIRM)
            self.assertTrue(r_fb["blocked"])
            self.assertTrue(r_fb["identity_mismatch"])

            # Simulated EIO during scandir fails closed immediately (never healthy!)
            with mock.patch("os.scandir", side_effect=OSError(5, "Input/output error")):
                r_io = evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=2, now=30.0)
            self.assertEqual(r_io["status"], STATUS_OUTAGE)
            self.assertTrue(r_io["blocked"])
            self.assertTrue(any("OSError" in e for e in r_io["errors"]))

    def test_media_sync_integration_blocks_all_mutations_persists_0600_and_survives_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_d, media_d, _dl_d, state_d = self._make_dirs(root)
            state_file = state_d / "media_sync_state.json"
            s = SyncSettings(
                data_dir=str(data_d),
                media_dir=str(media_d),
                canary_name=".mount_ok",
                require_separate_device=False,
                state_file=str(state_file),
                heartbeat_file=str(state_d / "hb"),
                dry_run=False,
                retention_delete_enabled=True,
                enable_scan_guard=True,
                scan_guard_stable_cycles=2,
                scan_guard_pause_jellyfin_task=True,
                scan_guard_alerts_enabled=True,
                enable_auto_import=True,
                enable_backlog_search=True,
                enable_maintainerr_guard=True,
                enable_deletion_sync=True,
                jellyfin_url="http://127.0.0.1:8096",
                jellyfin_key="jf-synth-key",
                radarr_url="http://127.0.0.1:7878",
                radarr_key="rad-synth-key",
            )
            d1 = media_sync.MediaSyncRuntime(s, apply=True)
            jf = _FakeJellyfinTasks()
            d1.jellyfin = jf  # type: ignore[assignment]
            rad_posts = []
            d1.radarr.queue = lambda **kw: []  # type: ignore[method-assign]
            d1.radarr.library = lambda ep, **kw: [{"id": 1, "title": "X"}]  # type: ignore[method-assign]
            d1.radarr.tags = lambda **kw: {}  # type: ignore[method-assign]
            d1.radarr.post_command = lambda p, **kw: rad_posts.append(p) or True  # type: ignore[method-assign]

            # Baseline healthy cycle persists 0600 state file
            sum0 = d1.run_cycle(force_all=True, now_epoch=100.0)
            self.assertEqual(sum0["scan_guard"]["status"], STATUS_HEALTHY)
            self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)

            # Outage: move media_dir away, verify ZERO mutations/refreshes/backlog/deletions & NO fallback dir created!
            media_bak = root / "media_bak"
            media_d.rename(media_bak)
            sum1 = d1.run_cycle(force_all=True, now_epoch=110.0)
            self.assertEqual(sum1["scan_guard"]["status"], STATUS_OUTAGE)
            self.assertTrue(sum1["retention"]["blocked"])
            self.assertTrue(sum1["tasks"]["scan_guard"]["blocked"])
            self.assertFalse(media_d.exists())
            self.assertEqual(rad_posts, [])
            self.assertEqual(jf.refresh_calls, 0)
            self.assertEqual(jf.triggers, [])

            # Simulate daemon restart mid-outage: loads persisted outage + dedup key + saved Jellyfin triggers!
            d2 = media_sync.MediaSyncRuntime(s, apply=True)
            d2.jellyfin = jf  # type: ignore[assignment]
            d2.radarr.queue = lambda **kw: []  # type: ignore[method-assign]
            d2.radarr.library = lambda ep, **kw: [{"id": 1, "title": "X"}]  # type: ignore[method-assign]
            d2.radarr.tags = lambda **kw: {}  # type: ignore[method-assign]
            d2.radarr.post_command = lambda p, **kw: rad_posts.append(p) or True  # type: ignore[method-assign]
            sum2 = d2.run_cycle(force_all=True, now_epoch=120.0)
            self.assertEqual(sum2["scan_guard"]["status"], STATUS_OUTAGE)
            self.assertEqual(sum2["events"], [])  # Deduplicated across restart!
            self.assertIsNotNone(d2._scan_guard_state["jellyfin_refresh_backup"])

            # Restore exact original media_dir (same dev/ino/canary) -> 1st stable still blocked -> 2nd recovers + restores!
            media_bak.rename(media_d)
            sum3 = d2.run_cycle(force_all=True, now_epoch=130.0)
            self.assertEqual(sum3["scan_guard"]["status"], STATUS_STABILIZING)
            self.assertTrue(sum3["tasks"]["scan_guard"]["blocked"])
            self.assertEqual(jf.triggers, [])
            sum4 = d2.run_cycle(force_all=True, now_epoch=140.0)
            self.assertEqual(sum4["scan_guard"]["status"], STATUS_HEALTHY)
            self.assertEqual(jf.triggers, jf.orig_triggers)
            self.assertEqual(sum4["events"][0]["event_type"], "storage_recovered")

            # Missing DATA_ROOT with state_file inside DATA_ROOT must NOT recreate DATA_ROOT!
            s_in_data = SyncSettings(
                data_dir=str(data_d),
                media_dir=str(media_d),
                require_separate_device=False,
                state_file=str(data_d / "media_sync_state.json"),
                enable_scan_guard=True,
            )
            d_in = media_sync.MediaSyncRuntime(s_in_data, apply=True)
            data_bak = root / "data_bak"
            data_d.rename(data_bak)
            self.assertFalse(d_in._save_state(force=True))
            self.assertFalse(data_d.exists())
            data_bak.rename(data_d)

            # Doctor read-only summary reflects outage / manual confirm / stabilizing cleanly
            self.assertEqual(summarize_scan_guard_for_doctor(None)["status"], "inactive")
            self.assertTrue(summarize_scan_guard_for_doctor({"status": STATUS_MANUAL_CONFIRM, "jellyfin_refresh_backup": {"task_id": "x"}})["manual_confirm_required"])
            self.assertTrue(summarize_scan_guard_for_doctor({"status": STATUS_OUTAGE, "jellyfin_refresh_backup": {"task_id": "x"}})["jellyfin_refresh_paused"])

            # Verify default (enable_scan_guard=False) keeps normal behavior intact
            s_off = SyncSettings(data_dir=str(data_d), media_dir=str(media_d), require_separate_device=False, state_file=str(state_d / "off.json"))
            d_off = media_sync.MediaSyncRuntime(s_off, apply=False)
            sum_off = d_off.run_cycle(force_all=True, now_epoch=150.0)
            self.assertNotIn("scan_guard", sum_off)
            self.assertTrue(sum_off["mount_ok"])

    def test_doctor_surfaces_scan_guard_outage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_d, media_d, _dl_d, _state_d = self._make_dirs(root)
            env_f = root / ".env"
            env_f.write_text(
                f"DATA_ROOT={data_d}\nMEDIA_DIR={media_d}\nMOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false\n"
                f"MEDIA_SYNC_STATE_FILE={data_d / 'media_sync_state.json'}\n",
                encoding="utf-8",
            )
            (data_d / "media").mkdir()
            (data_d / "media_sync_state.json").write_text(
                json.dumps({"scan_guard": {"status": STATUS_OUTAGE, "consecutive_stable": 0, "required_stable_cycles": 3, "last_errors": ["missing canary"]}}),
                encoding="utf-8",
            )
            state_f = root / "installer-state.json"
            schema = ic.load_schema()
            state_f.write_text(json.dumps(ic.default_config(schema)), encoding="utf-8")

            class _FakeCp:
                def __init__(self, rc=0, stdout=""):
                    self.returncode = rc
                    self.stdout = stdout
                    self.stderr = ""

            def fake_run(argv, **kw):
                if "ps" in argv:
                    return _FakeCp(0, json.dumps([{"Service": "jellyfin", "State": "running", "Health": "healthy"}]))
                return _FakeCp(0, "")

            class _FakeHttp:
                def request(self, *a, **kw):
                    return 200, {}, None

            rep = doctor.run_doctor(
                schema=schema,
                env_example=REPO_ROOT / ".env.example",
                env_output=env_f,
                state_output=state_f,
                runner=fake_run,
                which=lambda _: "/usr/bin/docker",
                http_client=_FakeHttp(),
            )
            self.assertEqual(rep["scan_guard"]["status"], STATUS_OUTAGE)
            self.assertEqual(rep["install_state"], "unhealthy")
            self.assertEqual(rep["exit_code"], doctor.EXIT_UNHEALTHY)
            self.assertTrue(any("scan guard" in i.lower() for i in rep["issues"]))

    def test_jellyfin_client_update_task_triggers_uses_valid_http_signature(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        from toolkit.sync_clients import JellyfinApiClient

        seen: list[tuple[str, str]] = []

        class _H(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                seen.append((self.path, self.rfile.read(length).decode("utf-8")))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            cli = JellyfinApiClient(f"http://127.0.0.1:{srv.server_port}", "synth-tok")
            self.assertTrue(cli.update_task_triggers("task-ref-1", []))
            self.assertEqual(seen, [("/ScheduledTasks/task-ref-1/Triggers", "[]")])
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
