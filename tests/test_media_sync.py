"""Isolated synthetic tests for scripts/media_sync.py and scripts/toolkit/sync_*.py."""

from __future__ import annotations

import datetime as dt
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import media_sync  # noqa: E402
from toolkit.storage import StorageGuard  # noqa: E402
from toolkit.sync_cards import (  # noqa: E402
    CardTracker,
    build_event_card,
    build_progress_card,
    card_to_markdown,
    card_to_webhook_payload,
    extract_quality_label,
)
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_media_ops import (  # noqa: E402
    ImportClaimTracker,
    MissingItemTracker,
    RetryCircuitBreaker,
    check_library_consistency,
    classify_queue_record,
    evaluate_failed_requests,
    has_protected_tag,
    identity_keys,
    match_orphan_candidate,
)
from toolkit.sync_queue import (  # noqa: E402
    TIER_HEAVY,
    TIER_MODERATE,
    TIER_UNLIMITED,
    audit_user_access,
    classify_jellyfin_sessions,
    compute_cpu_iowait,
    compute_tuning_diff,
    plan_throttle_tier,
)
from toolkit.sync_retention import compute_storage_stage, plan_retention_actions  # noqa: E402

SYNTH_SECRET = "SYNTH_SECRET_VALUE_987654"


class _MockStackState:
    fail_sonarr = False


def _make_mock_handler(state: _MockStackState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: object) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            p = self.path.split("?", 1)[0]
            if p == "/Sessions":
                self._send_json(200, [{"RemoteEndPoint": "198.51.100.10", "NowPlayingItem": {"Id": "jf1", "ProviderIds": {"Tmdb": "100"}}}])
            elif p == "/Items":
                self._send_json(
                    200,
                    {
                        "Items": [
                            {"Id": "jf1", "Name": "Example Film", "Type": "Movie", "LocationType": "Virtual", "ProviderIds": {"Tmdb": "100"}},
                            {"Id": "jf2", "Name": "Missing Film", "Type": "Movie", "LocationType": "FileSystem", "Path": "/nonexistent/missing.mkv", "ProviderIds": {"Tmdb": "101"}},
                        ]
                    },
                )
            elif p == "/Users":
                self._send_json(200, [{"Name": "viewer", "Policy": {"IsDisabled": False, "EnableAllFolders": True, "IsAdministrator": False}}])
            elif p == "/api/v3/queue":
                if state.fail_sonarr and self.headers.get("X-Api-Key") == f"sonarr-{SYNTH_SECRET}":
                    self._send_json(500, {"error": f"boom token={SYNTH_SECRET}"})
                    return
                self._send_json(
                    200,
                    {
                        "records": [
                            {
                                "id": 1,
                                "title": "Example.Documentary.2025.1080p",
                                "status": "warning",
                                "trackedDownloadState": "importBlocked",
                                "trackedDownloadStatus": "warning",
                                "statusMessages": [{"title": "sample file detected", "messages": [f"apikey={SYNTH_SECRET}"]}],
                            }
                        ]
                    },
                )
            elif p == "/api/v3/movie":
                self._send_json(
                    200,
                    [{"id": 11, "title": "Old Film", "tmdbId": 200, "sizeOnDisk": 500, "tags": [1], "added": "2024-01-01T00:00:00Z"}],
                )
            elif p == "/api/v3/series":
                if state.fail_sonarr:
                    self._send_json(503, {"error": "unavailable"})
                    return
                self._send_json(200, [])
            elif p == "/api/v3/tag":
                self._send_json(200, [{"id": 1, "label": "keep"}])
            elif p == "/api":
                if "mode=queue" in self.path:
                    self._send_json(200, {"queue": {"slots": [{"filename": "Demo.Show.S01E01.1080p.HEVC", "status": "Downloading", "percentage": "55", "mb": "1200"}]}})
                elif "mode=get_config" in self.path:
                    self._send_json(200, {"config": {"misc": {"pause_on_post_processing": "0", "direct_unpack": "1", "direct_unpack_threads": "1", "cache_limit": "64M", "par2_threads": "4"}}})
                else:
                    self._send_json(200, {"status": True})
            elif p == "/api/v1/request":
                self._send_json(200, {"results": [{"id": 42, "status": 4}]})
            elif p == "/api/rules":
                self._send_json(200, [{"id": 1}])
            elif p == "/api/rules/exclusion":
                self._send_json(200, [])
            else:
                self._send_json(404, {})

        def log_message(self, _format: str, *_args: object) -> None:
            return

    return Handler


class MediaSyncSubsystemTests(unittest.TestCase):
    def test_settings_defaults_and_validation(self) -> None:
        s = SyncSettings()
        self.assertTrue(s.dry_run)
        self.assertFalse(s.retention_delete_enabled)
        self.assertFalse(s.stage3_delete_favorites)
        self.assertFalse(s.sab_throttle_enabled)
        self.assertEqual(s.validate(), [])

        bad = SyncSettings(storage_stage1_target_pct=85.0, storage_stage1_trigger_pct=80.0, notify_format="invalid")
        errs = bad.validate()
        self.assertGreaterEqual(len(errs), 2)

    def test_cards_sanitize_secrets_and_deduplicate(self) -> None:
        q = extract_quality_label("Example.Feature.2025.2160p.DV.HEVC")
        self.assertEqual(q, "2160p / Dolby Vision / HEVC")
        card = build_progress_card(
            f"Demo apikey={SYNTH_SECRET}",
            stage="Downloading",
            progress_pct=75,
            size_mb=2048,
            quality=q,
            detail=f"Bearer {SYNTH_SECRET}",
        )
        self.assertNotIn(SYNTH_SECRET, json.dumps(card))
        self.assertNotIn(SYNTH_SECRET, card_to_markdown(card))
        disc = card_to_webhook_payload(card, notify_format="discord", source="media-sync")
        self.assertIn("embeds", disc)
        self.assertNotIn(SYNTH_SECRET, json.dumps(disc))

        tracker = CardTracker(dedup_ttl_sec=60)
        self.assertTrue(tracker.should_emit("k1", now=100))
        self.assertFalse(tracker.should_emit("k1", now=120))
        self.assertTrue(tracker.should_emit("k1", now=200))

    def test_media_ops_claims_breaker_queue_matching_and_debounce(self) -> None:
        # Identity & protected tags
        k = identity_keys({"tmdbId": 10, "Path": "/media/Film/"})
        self.assertIn("provider:tmdb:10", k)
        self.assertTrue(has_protected_tag(["Keep", "other"], SyncSettings().protected_tags))
        self.assertFalse(has_protected_tag(["casual"], SyncSettings().protected_tags))

        # TTL import claims
        claims = ImportClaimTracker(ttl_sec=10)
        self.assertTrue(claims.claim("/tmp/a.mkv", now=100))
        self.assertFalse(claims.claim("/tmp/a.mkv", now=105))
        self.assertTrue(claims.claim("/tmp/a.mkv", now=115))
        claims.release("/tmp/a.mkv")
        self.assertTrue(claims.claim("/tmp/a.mkv", now=116))

        # Retry circuit breaker
        cb = RetryCircuitBreaker(max_retries=2, cooldown_sec=60, lockout_sec=600, long_lockout_sec=1200)
        self.assertEqual(cb.should_attempt("job1", now=100), (True, "initial"))
        cb.record_failure("job1", now=100)
        self.assertEqual(cb.should_attempt("job1", now=120), (False, "cooldown"))
        cb.record_failure("job1", now=200)
        self.assertEqual(cb.should_attempt("job1", now=300), (False, "locked_out"))
        self.assertEqual(cb.should_attempt("job1", now=900), (True, "lockout_reprobe"))
        cb.record_success("job1")
        self.assertEqual(cb.should_attempt("job1", now=901), (True, "initial"))

        # Queue classifier
        seen: dict[str, float] = {}
        rec = {
            "id": 7,
            "trackedDownloadState": "importBlocked",
            "trackedDownloadStatus": "warning",
            "statusMessages": [{"title": "sample file"}],
        }
        self.assertEqual(classify_queue_record(rec, first_seen=seen, now=100, fatal_grace_sec=60), "retry_wait")
        self.assertEqual(classify_queue_record(rec, first_seen=seen, now=170, fatal_grace_sec=60), "fatal_reject")

        # Orphan sequel-safe match
        cand = match_orphan_candidate(
            "Chronicle.II.S01E03.1080p.mkv",
            [{"title": "Chronicle III"}, {"title": "Chronicle II"}],
            media_type="tv",
        )
        self.assertIsNotNone(cand)
        self.assertEqual(cand["title"], "Chronicle II")

        # Library consistency & failed request proposals
        cons = check_library_consistency(
            [
                {"Id": "1", "Name": "A", "Type": "Movie", "LocationType": "Virtual"},
                {"Id": "2", "Name": "B", "Type": "Movie", "LocationType": "FileSystem", "Path": "/missing.mkv", "ProviderIds": {"Tmdb": "9"}},
                {"Id": "3", "Name": "C", "Type": "Movie", "LocationType": "FileSystem", "Path": "/missing2.mkv", "ProviderIds": {"Tmdb": "9"}},
            ],
            fs_exists_fn=lambda _p: False,
        )
        self.assertEqual(cons["virtual_items"], ["A"])
        self.assertEqual(len(cons["missing_files"]), 2)
        self.assertIn("provider:tmdb:9", cons["duplicate_provider_keys"])

        props = evaluate_failed_requests([{"id": 99, "status": 4}], breaker=RetryCircuitBreaker(), now=100)
        self.assertEqual(props, [{"request_id": "99", "retry_allowed": True, "reason": "initial"}])

        # Missing-item debounce (proposal only)
        miss = MissingItemTracker(min_cycles=2, min_sec=60)
        self.assertEqual(miss.observe("m1", present=False, now=100), "debouncing")
        self.assertEqual(miss.observe("m1", present=False, now=170), "propose_remove")
        self.assertEqual(miss.observe("m1", present=True, now=180), "present")

    def test_retention_fail_closed_protections_and_triple_opt_in(self) -> None:
        s = SyncSettings()
        now = dt.datetime(2026, 12, 24, tzinfo=dt.timezone.utc)
        self.assertEqual(compute_storage_stage(79.0, 0, s)[0], 0)
        self.assertEqual(compute_storage_stage(82.0, 0, s)[0], 1)
        self.assertEqual(compute_storage_stage(77.0, 1, s)[0], 1)  # hysteresis holds
        self.assertEqual(compute_storage_stage(74.0, 1, s)[0], 0)

        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            media = Path(td) / "media"
            data.mkdir()
            media.mkdir()
            # Missing canary -> MUST fail closed
            guard = StorageGuard(data_dir=str(data), media_dir=str(media), require_separate_device=False)
            p_miss = plan_retention_actions(
                items=[], active_sessions=[], exclusions=[], total_bytes=1000, used_bytes=950,
                current_stage=0, settings=s, guard=guard, now=now,
            )
            self.assertTrue(p_miss.blocked)

            (data / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (media / ".mount_ok").write_text("ok\n", encoding="utf-8")

            # Missing API data -> MUST fail closed
            p_api = plan_retention_actions(
                items=None, active_sessions=[], exclusions=[], total_bytes=1000, used_bytes=950,
                current_stage=0, settings=s, guard=guard, now=now,
            )
            self.assertTrue(p_api.blocked)

            items = [
                {"id": "1", "media_type": "movie", "title": "Protected Keep", "size_bytes": 200, "tag_labels": ["keep"], "added_at": "2020-01-01T00:00:00Z"},
                {"id": "2", "media_type": "movie", "title": "Fav Film", "size_bytes": 200, "is_favorite": True, "added_at": "2020-01-01T00:00:00Z"},
                {"id": "3", "media_type": "movie", "title": "Now Playing", "size_bytes": 200, "tmdbId": 555, "added_at": "2020-01-01T00:00:00Z"},
                {"id": "4", "media_type": "movie", "title": "Eligible Old", "size_bytes": 40, "watched": True, "added_at": "2020-01-01T00:00:00Z", "last_watched_at": "2020-02-01T00:00:00Z"},
            ]
            sessions = [{"NowPlayingItem": {"ProviderIds": {"Tmdb": "555"}}}]

            # Stage 3 with default settings: dry-run, protects keep/fav/playing, pauses downloader if exhausted
            deleted: list[str] = []
            plan = plan_retention_actions(
                items=items, active_sessions=sessions, exclusions=[], total_bytes=1000, used_bytes=980,
                current_stage=0, settings=s, guard=guard, now=now,
                delete_fn=lambda c: deleted.append(c.item_id) or True, apply=True,
            )
            self.assertTrue(plan.dry_run)
            self.assertEqual(deleted, [])
            self.assertEqual([c.item_id for c in plan.candidates], ["4"])
            self.assertEqual(plan.protected_count, 3)
            self.assertTrue(plan.pause_downloader)

            # Legacy planner is strictly proposal-only in ALL settings (never executes delete_fn)
            s_opt = SyncSettings(dry_run=False, retention_delete_enabled=True, stage3_delete_favorites=False)
            plan_opt = plan_retention_actions(
                items=items, active_sessions=sessions, exclusions=[], total_bytes=1000, used_bytes=980,
                current_stage=0, settings=s_opt, guard=guard, now=now,
                delete_fn=lambda c: deleted.append(c.item_id) or True, apply=True,
            )
            self.assertTrue(plan_opt.dry_run)
            self.assertEqual(plan_opt.applied_deletions, [])
            self.assertEqual(deleted, [])
            self.assertEqual([c.item_id for c in plan_opt.candidates], ["4"])

    def test_queue_throttle_tuning_diff_and_access_audit(self) -> None:
        self.assertEqual(compute_cpu_iowait((10, 0, 10, 80, 0), (20, 0, 20, 140, 20)), (20.0, 20.0))
        s = SyncSettings(sab_throttle_enabled=True)
        sess_local = classify_jellyfin_sessions([{"RemoteEndPoint": "127.0.0.1", "NowPlayingItem": {"Id": "1"}}])
        self.assertFalse(sess_local.remote_active)
        sess_trans = classify_jellyfin_sessions([{"RemoteEndPoint": "198.51.100.5", "NowPlayingItem": {"Id": "1"}, "TranscodingInfo": {"IsVideoDirect": False}}])
        self.assertTrue(sess_trans.remote_active)
        self.assertTrue(sess_trans.video_transcode)
        self.assertEqual(plan_throttle_tier(TIER_UNLIMITED, sess_trans, 10, 0, s).tier, TIER_HEAVY)
        self.assertEqual(plan_throttle_tier(TIER_MODERATE, sess_local, 65, 0, s).tier, TIER_MODERATE)
        self.assertEqual(plan_throttle_tier(TIER_MODERATE, sess_local, 50, 0, s).tier, TIER_UNLIMITED)

        diff_modern = compute_tuning_diff({"pause_on_post_processing": "0", "direct_unpack": "0", "direct_unpack_threads": "1", "cache_limit": "128M", "par2_threads": "4"})
        self.assertEqual(diff_modern, {"pause_on_post_processing": "1", "par2_threads": "2"})
        diff_legacy = compute_tuning_diff({"pause_on_post_processing": "1", "direct_unpack": "0", "direct_unpack_threads": "1", "cache_limit": "128M"})
        self.assertEqual(diff_legacy, {"par_option": "-m128 -t2"})

        audit = audit_user_access([{"Name": "alice", "Policy": {"EnableAllFolders": True, "IsAdministrator": False}}, {"Name": "svc", "Policy": {"EnableAllFolders": True}}], excluded_usernames=frozenset({"svc"}))
        self.assertEqual(len(audit["findings"]), 1)

    def test_daemon_end_to_end_idempotency_isolation_and_no_secret_echo(self) -> None:
        state = _MockStackState()
        server = HTTPServer(("127.0.0.1", 0), _make_mock_handler(state))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                data = Path(td) / "data"
                media = Path(td) / "media"
                data.mkdir()
                media.mkdir()
                (data / ".mount_ok").write_text("ok\n", encoding="utf-8")
                (media / ".mount_ok").write_text("ok\n", encoding="utf-8")
                base = f"http://127.0.0.1:{port}"
                s = SyncSettings(
                    jellyfin_url=base,
                    jellyfin_key=f"jf-{SYNTH_SECRET}",
                    radarr_url=base,
                    radarr_key=f"radarr-{SYNTH_SECRET}",
                    sonarr_url=base,
                    sonarr_key=f"sonarr-{SYNTH_SECRET}",
                    sabnzbd_url=base,
                    sabnzbd_key=f"sab-{SYNTH_SECRET}",
                    seerr_url=base,
                    seerr_key=f"seerr-{SYNTH_SECRET}",
                    maintainerr_url=base,
                    data_dir=str(data),
                    media_dir=str(media),
                    require_separate_device=False,
                    state_file=str(data / "state.json"),
                    heartbeat_file=str(data / "heartbeat"),
                    fatal_grace_sec=0.0,
                    dry_run=True,
                    sab_throttle_enabled=True,
                )
                rt = media_sync.MediaSyncRuntime(s, apply=False)
                run1 = rt.run_cycle(force_all=True, now_epoch=1000.0)
                run2 = rt.run_cycle(force_all=True, now_epoch=1010.0)
                # Idempotent: duplicate queue event emitted once, suppressed on run2
                self.assertEqual(len(run1["events"]), 2)
                self.assertEqual(len(run2["events"]), 0)
                self.assertTrue((data / "heartbeat").is_file())
                self.assertNotIn(SYNTH_SECRET, json.dumps(run1))
                self.assertFalse((data / "state.json").exists())

                # Failure isolation: Sonarr 500/503 does not crash cycle & blocks retention fail-closed
                state.fail_sonarr = True
                run_fail = rt.run_cycle(force_all=True, now_epoch=1020.0)
                self.assertTrue(run_fail["retention"]["blocked"])
                self.assertTrue(any("sonarr" in e for e in run_fail["errors"]))
                self.assertIsNotNone(run_fail["consistency"])
                self.assertNotIn(SYNTH_SECRET, json.dumps(run_fail))
        finally:
            server.shutdown()
            server.server_close()

        # CLI mock-demo and config-check work offline
        cp_demo = subprocess.run([sys.executable, str(SCRIPTS / "media_sync.py"), "--mock-demo"], text=True, capture_output=True, timeout=15)
        self.assertEqual(cp_demo.returncode, 0, cp_demo.stderr)
        self.assertEqual(json.loads(cp_demo.stdout)["mode"], "mock-demo")

    def test_cli_once_dry_run_read_only_while_locked_and_heartbeat_fsync(self) -> None:
        import fcntl
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            data = d / "data"
            media = data / "media"
            media.mkdir(parents=True)
            (data / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (media / ".mount_ok").write_text("ok\n", encoding="utf-8")
            lock_f = d / "daemon.lock"
            hb_f = d / "heartbeat"
            state_f = d / "state.json"

            env = {
                **os.environ,
                "DATA_ROOT": str(data),
                "MEDIA_DIR": str(media),
                "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "false",
                "MEDIA_SYNC_STATE_FILE": str(state_f),
                "MEDIA_SYNC_HEARTBEAT_FILE": str(hb_f),
                "MEDIA_SYNC_DRY_RUN": "true",
            }
            # Hold exclusive daemon lock: --once --dry-run must succeed and write 0 files
            with open(lock_f, "w", encoding="utf-8") as lfh:
                fcntl.flock(lfh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                cp_ro = subprocess.run(
                    [sys.executable, str(SCRIPTS / "media_sync.py"), "--once", "--dry-run", "--lock-file", str(lock_f)],
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(cp_ro.returncode, 0, cp_ro.stderr + cp_ro.stdout)
                self.assertTrue(json.loads(cp_ro.stdout)["dry_run"])
                self.assertFalse(hb_f.exists(), "--once --dry-run must not write heartbeat")
                self.assertFalse(state_f.exists(), "--once --dry-run must not write state")

                # Mutating path (--once --apply with DRY_RUN=false) MUST stay lock-protected (exit 2)
                cp_mut = subprocess.run(
                    [sys.executable, str(SCRIPTS / "media_sync.py"), "--once", "--apply", "--lock-file", str(lock_f)],
                    env={**env, "MEDIA_SYNC_DRY_RUN": "false"},
                    text=True,
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(cp_mut.returncode, 2, cp_mut.stderr + cp_mut.stdout)

            # Daemon/runtime heartbeat uses flush + fsync + atomic replace (0600)
            s = SyncSettings(
                data_dir=str(data),
                media_dir=str(media),
                require_separate_device=False,
                state_file=str(state_f),
                heartbeat_file=str(hb_f),
            )
            rt = media_sync.MediaSyncRuntime(s, apply=False, write_heartbeat=True)
            with mock.patch("os.fsync") as m_fsync:
                rt._write_heartbeat()
            m_fsync.assert_called_once()
            self.assertTrue(hb_f.is_file())
            self.assertEqual(os.stat(hb_f).st_mode & 0o777, 0o600)
            self.assertEqual(list(d.glob("*.tmp")), [])

            # Error isolation: OSError during heartbeat leaves no crash and no stale tmp file
            with mock.patch("os.replace", side_effect=OSError("disk full")):
                rt._write_heartbeat()
            self.assertEqual(list(d.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
