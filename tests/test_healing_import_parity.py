"""Regression tests for MediaSync auto-healing and download/import automation parity."""

from __future__ import annotations

import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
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
from toolkit.storage import latest_mtime  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_media_ops import (  # noqa: E402
    ImportClaimTracker,
    RetryCircuitBreaker,
    classify_queue_record,
    is_blocked_queue_record,
    is_delayed_queue_record,
    sab_status_map,
)
from toolkit.sync_tasks import (  # noqa: E402
    run_backlog_search_task,
    run_force_import_task,
    run_orphan_alias_import_task,
    run_queue_healing_task,
    run_request_healing_task,
    run_sab_queue_control_task,
    run_usenet_cleanup_task,
)

UTC = datetime.timezone.utc


class _QueueClient:
    configured = True

    def __init__(self, *, remove_ok: bool = True, cmd_ok: bool = True) -> None:
        self.remove_ok = remove_ok
        self.cmd_ok = cmd_ok
        self.removed: list[tuple[object, dict]] = []
        self.commands: list[dict] = []

    def remove_queue_item(self, queue_id, **kwargs) -> bool:
        self.removed.append((queue_id, kwargs))
        return self.remove_ok

    def post_command(self, cmd: dict) -> bool:
        if not self.cmd_ok:
            return False
        self.commands.append(cmd)
        return True


class _ImportClient:
    configured = True

    def __init__(self, *, cands=None, episodes=None, episode_by_id=None, movie_by_id=None, cmd_ok: bool = True) -> None:
        self._cands = cands
        self._episodes = episodes
        self._episode_by_id = episode_by_id or {}
        self._movie_by_id = movie_by_id or {}
        self.cmd_ok = cmd_ok
        self.commands: list[dict] = []
        self.removed: list[tuple[object, dict]] = []

    def manual_import_candidates(self, _folder: str):
        return self._cands

    def episodes(self, _series_id: int):
        return self._episodes

    def episode(self, ep_id):
        return self._episode_by_id.get(ep_id)

    def movie(self, mv_id):
        return self._movie_by_id.get(mv_id)

    def post_command(self, cmd: dict) -> bool:
        if not self.cmd_ok:
            return False
        self.commands.append(cmd)
        return True

    def remove_queue_item(self, queue_id, **kwargs) -> bool:
        self.removed.append((queue_id, kwargs))
        return True


class _BacklogClient:
    configured = True

    def __init__(self, episodes_map: dict[int, list[dict] | None], episode_by_id: dict[int, dict] | None = None) -> None:
        self.episodes_map = episodes_map
        self.episode_by_id = episode_by_id or {}
        self.commands: list[dict] = []

    def episodes(self, series_id: int):
        return self.episodes_map.get(series_id)

    def episode(self, ep_id: int):
        return self.episode_by_id.get(ep_id)

    def post_command(self, cmd: dict) -> bool:
        self.commands.append(cmd)
        return True


class _SabStub:
    configured = True

    def __init__(self) -> None:
        self.resumed: list[str] = []
        self.switched: list[tuple[str, int]] = []
        self.deleted: list[tuple[str, bool]] = []
        self.priorities: list[tuple[str, int]] = []

    def resume_slot(self, nzo_id: str) -> bool:
        self.resumed.append(nzo_id)
        return True

    def switch_slot(self, nzo_id: str, position: int) -> bool:
        self.switched.append((nzo_id, position))
        return True

    def delete_queue_item(self, nzo_id: str, *, del_files: bool = False) -> bool:
        self.deleted.append((nzo_id, del_files))
        return True

    def queue_priority(self, nzo_id: str, prio: int) -> bool:
        self.priorities.append((nzo_id, prio))
        return True


class _SeerrStub:
    configured = True

    def __init__(self, results: dict[int, dict | None]) -> None:
        self.results = results
        self.retried: list[int] = []

    def retry_request_result(self, rid: int):
        self.retried.append(rid)
        return self.results.get(rid)


class _FlakyGuard:
    def __init__(self, ok_calls: int) -> None:
        self.remaining = ok_calls

    def verify_integrity(self) -> tuple[bool, list[str]]:
        if self.remaining > 0:
            self.remaining -= 1
            return True, []
        return False, ["mount lost"]


class TestHealingAndImportParity(unittest.TestCase):
    def test_queue_classifier_isolation_sab_processing_failed_and_delay(self) -> None:
        seen: dict[str, float] = {}
        r_rad = {"id": 1, "trackedDownloadState": "importBlocked", "trackedDownloadStatus": "warning", "statusMessages": []}
        r_son = {"id": 1, "trackedDownloadState": "importBlocked", "trackedDownloadStatus": "warning", "statusMessages": []}
        self.assertEqual(classify_queue_record(r_rad, first_seen=seen, now=100.0, service="radarr"), "retry_wait")
        self.assertEqual(classify_queue_record(r_son, first_seen=seen, now=500.0, service="sonarr"), "retry_wait")
        self.assertIn("radarr:1", seen)
        self.assertIn("sonarr:1", seen)
        self.assertEqual(seen["radarr:1"], 100.0)
        self.assertEqual(seen["sonarr:1"], 500.0)

        # Active SAB unpack/repair protects queue entry even if trackedDownloadState says importBlocked
        sab_st = sab_status_map([{"nzo_id": "nzo-1", "status": "Extracting"}, {"nzo_id": "nzo-2", "status": "Failed"}])
        rec_unpack = {
            "id": 9,
            "downloadId": "nzo-1",
            "trackedDownloadState": "importBlocked",
            "trackedDownloadStatus": "warning",
            "statusMessages": [{"messages": ["repair failed"]}],
        }
        self.assertEqual(classify_queue_record(rec_unpack, first_seen=seen, now=1000.0, service="radarr", sab_status=sab_st), "ok")

        # SAB Failed triggers fatal_reject after grace even without *arr error messages
        rec_sab_fail = {"id": 10, "downloadId": "nzo-2", "trackedDownloadState": "downloading", "statusMessages": []}
        self.assertEqual(
            classify_queue_record(rec_sab_fail, first_seen=seen, now=100.0, fatal_grace_sec=60.0, service="radarr", sab_status=sab_st),
            "retry_wait",
        )
        self.assertEqual(
            classify_queue_record(rec_sab_fail, first_seen=seen, now=170.0, fatal_grace_sec=60.0, service="radarr", sab_status=sab_st),
            "fatal_reject",
        )

        # DelayProfile entries without downloadId are recognized
        self.assertTrue(is_delayed_queue_record({"status": "delay", "downloadId": ""}))
        self.assertFalse(is_delayed_queue_record({"status": "delay", "downloadId": "nzo-x"}))

    def test_queue_healing_orphan_cleanup_fail_closed_sab_and_targeted_search(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing_path = str(Path(td) / "already-moved")
            blocked_dir = Path(td) / "blocked-empty"
            blocked_dir.mkdir()
            (blocked_dir / ".media_integrity_blocked").write_text("bad", encoding="utf-8")

            client = _QueueClient()
            breaker = RetryCircuitBreaker(max_retries=2, cooldown_sec=60.0)
            settings = SyncSettings(fatal_grace_sec=10.0, stuck_deadman_sec=900.0)
            seen: dict[str, float] = {"radarr:999": 10.0, "sonarr:999": 10.0}

            # Missing SAB queue with require_sab_queue=True fails closed
            r_blk = run_queue_healing_task(
                app_name="radarr", client=client, queue_records=[], first_seen=seen,
                breaker=breaker, settings=settings, now=100.0, apply_actions=True,
                sab_queue=None, require_sab_queue=True,
            )
            self.assertTrue(r_blk["blocked"])
            self.assertEqual(client.removed, [])

            # mount_ok=False must NOT classify missing outputPath as orphaned
            q_orphan = [{"id": 5, "title": "Gone Movie", "outputPath": missing_path, "statusMessages": [{"messages": ["No files found are eligible for import"]}]}]
            r_nomount = run_queue_healing_task(
                app_name="radarr", client=client, queue_records=q_orphan, first_seen=seen,
                breaker=breaker, settings=settings, now=100.0, apply_actions=True, mount_ok=False,
            )
            self.assertEqual(r_nomount["applied"], [])
            self.assertEqual(client.removed, [])

            # With mount_ok=True: orphan cleaned without blocklist/removeFromClient; blocked marker untouched
            # Path-mapping mismatch (outside downloads_dir) and healthy importPending are NOT treated as orphaned
            outside_orphan = [{"id": 98, "title": "Mapped Elsewhere", "outputPath": "/other-mount/movie", "statusMessages": [{"messages": ["no files found"]}]}]
            r_outside = run_queue_healing_task(
                app_name="sonarr", client=client, queue_records=outside_orphan, first_seen=seen,
                breaker=breaker, settings=settings, now=100.0, apply_actions=True,
                sab_queue={"slots": []}, require_sab_queue=True, mount_ok=True, downloads_dir=td,
            )
            self.assertEqual(r_outside["applied"], [])
            seen["radarr:999"] = 10.0  # re-seed after radarr call above pruned radarr:999
            queue = [
                q_orphan[0],
                {"id": 6, "title": "Blocked Marker", "outputPath": str(blocked_dir), "statusMessages": [{"messages": ["no files found"]}]},
                {
                    "id": 7,
                    "title": "Bad Show S01E02",
                    "episodeId": 42,
                    "trackedDownloadState": "importBlocked",
                    "trackedDownloadStatus": "warning",
                    "statusMessages": [{"messages": ["corrupted archive"]}],
                },
            ]
            # First pass starts fatal grace timer for id=7, cleans orphan id=5
            r1 = run_queue_healing_task(
                app_name="sonarr", client=client, queue_records=queue, first_seen=seen,
                breaker=breaker, settings=settings, now=100.0, apply_actions=True,
                sab_queue={"slots": []}, require_sab_queue=True, mount_ok=True,
            )
            self.assertEqual(len(r1["applied"]), 1)
            self.assertEqual(r1["applied"][0]["action"], "cleanup_orphan")
            self.assertEqual(client.removed[0], (5, {"remove_from_client": False, "blocklist": False, "skip_redownload": True}))
            self.assertIn("radarr:999", seen)  # unrelated service key preserved!
            self.assertNotIn("sonarr:999", seen)  # stale sonarr key pruned!

            # After fatal grace, id=7 is blocklisted with skip_redownload=True + targeted EpisodeSearch
            r2 = run_queue_healing_task(
                app_name="sonarr", client=client, queue_records=queue[1:], first_seen=seen,
                breaker=breaker, settings=settings, now=120.0, apply_actions=True,
                sab_queue={"slots": []}, require_sab_queue=True, mount_ok=True,
            )
            self.assertEqual(r2["applied"][0]["action"], "blocklist_replace")
            self.assertEqual(client.removed[1], (7, {"blocklist": True, "skip_redownload": True}))
            self.assertEqual(client.commands, [{"name": "EpisodeSearch", "episodeIds": [42]}])

            # Failed queue removal must NOT fire replacement search
            fail_cli = _QueueClient(remove_ok=False)
            seen_f: dict[str, float] = {"radarr:8": 1.0}
            r_fail = run_queue_healing_task(
                app_name="radarr", client=fail_cli,
                queue_records=[{"id": 8, "movieId": 55, "trackedDownloadState": "importBlocked", "statusMessages": [{"messages": ["encrypted"]}]}],
                first_seen=seen_f, breaker=RetryCircuitBreaker(), settings=settings, now=50.0, apply_actions=True,
            )
            self.assertFalse(r_fail["ok"])
            self.assertEqual(fail_cli.commands, [])

    def test_hierarchical_claims_and_force_import_settle_inflight_and_already_imported(self) -> None:
        claims = ImportClaimTracker(ttl_sec=60.0)
        self.assertTrue(claims.claim("/dl/Show.S01", now=100.0))
        self.assertFalse(claims.claim("/dl/Show.S01/ep01.mkv", now=105.0))
        self.assertTrue(claims.claim("/dl/Show.S02/ep01.mkv", now=105.0))
        claims.release("/dl/Show.S01")
        self.assertTrue(claims.claim("/dl/Show.S01/ep01.mkv", now=106.0))

        self.assertFalse(is_blocked_queue_record({"trackedDownloadState": "importPending", "trackedDownloadStatus": "ok"}))
        self.assertTrue(is_blocked_queue_record({"trackedDownloadState": "importPending", "trackedDownloadStatus": "warning"}))
        self.assertTrue(is_blocked_queue_record({"trackedDownloadState": "completed", "statusMessages": [{"messages": ["Title mismatch"]}]}))

        with tempfile.TemporaryDirectory() as td:
            dl = Path(td) / "complete"
            dl.mkdir()
            item_dir = dl / "Synth.Movie.2026"
            item_dir.mkdir()
            good = item_dir / "Synth.Movie.2026.mkv"
            good.write_bytes(b"x" * 2048)

            cli = _ImportClient(
                cands=[{"path": str(good), "size": 60 * 1024 * 1024, "movie": {"id": 10}, "rejections": []}],
                movie_by_id={10: {"id": 10, "hasFile": False}},
            )
            in_flight: dict[str, dict] = {}
            first_seen: dict[str, float] = {}
            rec_healthy = [{"id": 1, "trackedDownloadState": "importPending", "trackedDownloadStatus": "ok", "outputPath": str(item_dir)}]
            rec_blocked = [{"id": 2, "movieId": 10, "downloadId": "nzo-2", "trackedDownloadState": "importBlocked", "outputPath": str(item_dir), "title": "Synth Movie"}]

            # Healthy importPending is ignored
            self.assertEqual(
                run_force_import_task(
                    app_name="radarr", client=cli, queue_records=rec_healthy, downloads_dir=str(dl),
                    mount_ok=True, apply_actions=True, min_size_mb=1.0, claims=ImportClaimTracker(),
                )["proposals"],
                [],
            )

            # Settle window holds first call at t=100, dispatches at t=120
            local_claims = ImportClaimTracker(ttl_sec=180.0)
            self.assertEqual(
                run_force_import_task(
                    app_name="radarr", client=cli, queue_records=rec_blocked, downloads_dir=str(dl),
                    mount_ok=True, apply_actions=True, min_size_mb=1.0, claims=local_claims,
                    in_flight=in_flight, blocked_first_seen=first_seen, settle_sec=15.0, now=100.0,
                )["applied"],
                [],
            )
            r_go = run_force_import_task(
                app_name="radarr", client=cli, queue_records=rec_blocked, downloads_dir=str(dl),
                mount_ok=True, apply_actions=True, min_size_mb=1.0, claims=local_claims,
                in_flight=in_flight, blocked_first_seen=first_seen, settle_sec=15.0, now=120.0,
            )
            self.assertEqual(len(r_go["applied"]), 1)
            self.assertEqual(cli.commands[0]["files"][0]["downloadId"], "nzo-2")
            self.assertTrue(local_claims.is_claimed(str(good), now=121.0))

            # Once movie reports hasFile=True, in-flight job settles, cleans queue w/o blocklist, releases claim
            cli._movie_by_id[10] = {"id": 10, "hasFile": True}
            r_settle = run_force_import_task(
                app_name="radarr", client=cli, queue_records=rec_blocked, downloads_dir=str(dl),
                mount_ok=True, apply_actions=True, min_size_mb=1.0, claims=local_claims,
                in_flight=in_flight, blocked_first_seen=first_seen, settle_sec=15.0, now=130.0,
            )
            self.assertEqual(len(r_settle["settled"]), 1)
            self.assertEqual(cli.removed[0], (2, {"remove_from_client": False, "blocklist": False, "skip_redownload": True}))
            self.assertFalse(local_claims.is_claimed(str(good), now=131.0))

            # Timeout releases claim cleanly
            cli_to = _ImportClient(movie_by_id={10: {"id": 10, "hasFile": False}})
            to_claims = ImportClaimTracker(ttl_sec=180.0)
            to_claims.claim(str(good), now=200.0)
            to_flight = {"radarr:3": {"queue_id": 3, "movie_id": 10, "first_seen": 200.0, "paths": [str(good)]}}
            r_to = run_force_import_task(
                app_name="radarr", client=cli_to, queue_records=[], downloads_dir=str(dl),
                mount_ok=True, apply_actions=True, claims=to_claims, in_flight=to_flight, timeout_sec=60.0, now=300.0,
            )
            self.assertFalse(r_to["ok"])
            self.assertEqual(to_flight, {})
            self.assertFalse(to_claims.is_claimed(str(good), now=301.0))

            # Already-imported blocked queue entry with missing outputPath cleaned without ManualImport
            rec_gone = [{"id": 4, "movieId": 10, "trackedDownloadState": "importBlocked", "outputPath": str(dl / "removed-dir"), "title": "Imported"}]
            cli_imp = _ImportClient(movie_by_id={10: {"id": 10, "hasFile": True}})
            r_imp = run_force_import_task(
                app_name="radarr", client=cli_imp, queue_records=rec_gone, downloads_dir=str(dl),
                mount_ok=True, apply_actions=True,
            )
            self.assertEqual(r_imp["applied"][0]["action"], "cleanup_imported")
            self.assertEqual(cli_imp.commands, [])

            # validate_media_files + require_ffprobe fails closed if ffprobe missing
            with mock.patch("toolkit.media_check.shutil.which", return_value=None):
                r_probe = run_force_import_task(
                    app_name="radarr", client=cli, queue_records=rec_blocked, downloads_dir=str(dl),
                    mount_ok=True, apply_actions=False, min_size_mb=1.0,
                    validate_media_files=True, require_ffprobe=True,
                )
                self.assertEqual(r_probe["proposals"], [])

    def test_orphan_import_latest_mtime_aliases_active_paths_and_episode_verify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dl = Path(td) / "complete"
            dl.mkdir()
            folder = dl / "Alt.Series.Name.S01E03.1080p"
            folder.mkdir()
            ep_file = folder / "Alt.Series.Name.S01E03.1080p.mkv"
            ep_file.write_bytes(b"v" * 2048)

            now = 5000.0
            os.utime(folder, (1000.0, 1000.0))
            os.utime(ep_file, (4950.0, 4950.0))  # fresh child file -> NOT settled!
            self.assertEqual(latest_mtime(str(folder)), 4950.0)

            lib = [{"id": 7, "title": "Primary Show", "alternateTitles": [{"title": "Alt Series Name"}]}]
            cli = _ImportClient(
                cands=[{"path": str(ep_file), "size": 60 * 1024 * 1024, "episodes": [{"id": 999}], "rejections": []}],
                episodes=[{"id": 103, "seasonNumber": 1, "episodeNumber": 3}],
            )
            r_fresh = run_orphan_alias_import_task(
                app_name="sonarr", client=cli, library_items=lib, active_titles=set(),
                downloads_dir=str(dl), mount_ok=True, now=now, settle_sec=180.0, min_size_mb=1.0, apply_actions=True,
            )
            self.assertEqual(r_fresh["proposals"], [])

            # Backdate child file -> now settled, active_paths still protects it
            os.utime(ep_file, (1000.0, 1000.0))
            r_ap = run_orphan_alias_import_task(
                app_name="sonarr", client=cli, library_items=lib, active_titles=set(),
                downloads_dir=str(dl), mount_ok=True, now=now, settle_sec=180.0, min_size_mb=1.0,
                active_paths={str(folder)}, apply_actions=True,
            )
            self.assertEqual(r_ap["proposals"], [])

            # Bogus candidate episode id=999 filtered out against real episodes=[103]
            r_bogus = run_orphan_alias_import_task(
                app_name="sonarr", client=cli, library_items=lib, active_titles=set(),
                downloads_dir=str(dl), mount_ok=True, now=now, settle_sec=180.0, min_size_mb=1.0, apply_actions=True,
            )
            self.assertEqual(r_bogus["applied"], [])

            # Matching real episode id=103 imports cleanly via alternate title & respects cooldown
            cli._cands = [{"path": str(ep_file), "size": 60 * 1024 * 1024, "episodes": [{"id": 103}], "rejections": []}]
            recent: dict[str, float] = {}
            r_ok = run_orphan_alias_import_task(
                app_name="sonarr", client=cli, library_items=lib, active_titles=set(),
                downloads_dir=str(dl), mount_ok=True, now=now, settle_sec=180.0, min_size_mb=1.0,
                recent_imports=recent, apply_actions=True,
            )
            self.assertEqual(len(r_ok["applied"]), 1)
            self.assertEqual(cli.commands[0]["files"][0]["episodeIds"], [103])
            r_cd = run_orphan_alias_import_task(
                app_name="sonarr", client=cli, library_items=lib, active_titles=set(),
                downloads_dir=str(dl), mount_ok=True, now=now + 30.0, settle_sec=180.0, min_size_mb=1.0,
                recent_imports=recent, apply_actions=True,
            )
            self.assertEqual(r_cd["applied"], [])

    def test_backlog_search_episode_level_fresh_disk_sab_hasfile_and_fast_fail(self) -> None:
        now_dt = datetime.datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
        now = now_dt.timestamp()
        with tempfile.TemporaryDirectory() as td:
            show_dir = Path(td) / "Harbor Show"
            show_dir.mkdir()
            (show_dir / "Harbor.Show.S01E05.mkv").write_bytes(b"ok")

            series = [{"id": 1, "title": "Harbor Show", "monitored": True, "path": str(show_dir), "qualityProfileId": 3}]
            eps = [
                {"id": 100, "seasonNumber": 0, "episodeNumber": 1, "monitored": True, "hasFile": False, "airDateUtc": "2026-06-01T00:00:00Z"},  # special
                {"id": 101, "seasonNumber": 1, "episodeNumber": 1, "monitored": True, "hasFile": False, "airDateUtc": "2026-06-10T10:00:00Z"},  # <4h ago
                {"id": 102, "seasonNumber": 1, "episodeNumber": 2, "monitored": True, "hasFile": False, "airDateUtc": "2026-06-09T12:00:00Z"},  # fresh 24h
                {"id": 103, "seasonNumber": 1, "episodeNumber": 3, "monitored": True, "hasFile": False, "airDateUtc": "2026-06-01T00:00:00Z"},  # queued
                {"id": 104, "seasonNumber": 1, "episodeNumber": 4, "monitored": True, "hasFile": False, "airDateUtc": "2026-06-01T00:00:00Z"},  # in SAB
                {"id": 105, "seasonNumber": 1, "episodeNumber": 5, "monitored": True, "hasFile": False, "airDateUtc": "2026-06-01T00:00:00Z"},  # on disk
                {"id": 106, "seasonNumber": 1, "episodeNumber": 6, "monitored": True, "hasFile": False, "airDateUtc": "2026-06-01T00:00:00Z"},  # eligible old
                {"id": 107, "seasonNumber": 1, "episodeNumber": 7, "monitored": True, "hasFile": False, "airDateUtc": "2026-06-01T00:00:00Z"},  # hasFile before alert
            ]
            cli = _BacklogClient({1: eps}, episode_by_id={107: {"id": 107, "hasFile": True}})
            breaker = RetryCircuitBreaker(max_retries=2, cooldown_sec=60.0, lockout_sec=3600.0, long_lockout_sec=86400.0)
            breaker.record_failure("backlog:sonarr:ep:107", now=now - 20)
            breaker.record_failure("backlog:sonarr:ep:107", now=now - 10)
            fresh_state: dict[str, float] = {}

            res = run_backlog_search_task(
                app_name="sonarr", client=cli, items=series, breaker=breaker, now=now, apply_actions=True,
                episode_level=True, max_per_cycle=4, queued_episode_ids={103},
                sab_filenames=["Harbor.Show.S01E04.1080p.WEB-DL"],
                mount_ok=True, now_utc_dt=now_dt, fresh_state=fresh_state,
                episode_grace_period_sec=0.0,
            )
            # Only ep 102 (fresh silent probe) and ep 106 (normal backlog) searched via EpisodeSearch!
            self.assertEqual(
                cli.commands,
                [{"name": "EpisodeSearch", "episodeIds": [102]}, {"name": "EpisodeSearch", "episodeIds": [106]}],
            )
            # ep 107 had hasFile=True on live re-check -> NO false lockout alert!
            self.assertEqual(res["lockout_alerts"], [])
            # ep 102 is inside 4h fresh cooldown; ep 106 inside 60s breaker cooldown; ep 107 now hasFile=True
            eps[7]["hasFile"] = True
            run_backlog_search_task(
                app_name="sonarr", client=cli, items=series, breaker=breaker, now=now + 30, apply_actions=True,
                episode_level=True, max_per_cycle=4, queued_episode_ids={103},
                sab_filenames=["Harbor.Show.S01E04.1080p.WEB-DL"],
                mount_ok=True, now_utc_dt=now_dt, fresh_state=fresh_state,
            )
            self.assertEqual(len(cli.commands), 2)

            # Fast-fail after 3 consecutive episodes() None errors
            fail_cli = _BacklogClient({1: None, 2: None, 3: None, 4: []})
            r_ff = run_backlog_search_task(
                app_name="sonarr", client=fail_cli,
                items=[{"id": i, "title": f"S{i}", "monitored": True} for i in (1, 2, 3, 4)],
                breaker=RetryCircuitBreaker(), now=now, apply_actions=False,
                episode_level=True, discovery_fast_fail_errors=3,
            )
            self.assertTrue(r_ff["discovery_incomplete"])
            self.assertFalse(r_ff["ok"])
            self.assertEqual(len(r_ff["errors"]), 3)

            # Radarr skips unreleased & queued movies
            rad_cli = _QueueClient()
            r_rad = run_backlog_search_task(
                app_name="radarr", client=rad_cli,
                items=[
                    {"id": 1, "title": "Unreleased", "monitored": True, "hasFile": False, "isAvailable": False, "status": "announced"},
                    {"id": 2, "title": "Queued", "monitored": True, "hasFile": False, "isAvailable": True, "status": "released"},
                    {"id": 3, "title": "Missing", "monitored": True, "hasFile": False, "isAvailable": True, "status": "released"},
                ],
                breaker=RetryCircuitBreaker(), now=now, apply_actions=True, queued_movie_ids={2},
            )
            self.assertEqual([a["id"] for a in r_rad["applied"]], [3])

    def test_sab_queue_control_switch_mode_and_sequel_safe_purge(self) -> None:
        sab = _SabStub()
        q = {
            "slots": [
                {"nzo_id": "e3", "filename": "Example.Show.S01E03.1080p", "status": "Paused"},
                {"nzo_id": "e1", "filename": "Example.Show.S01E01.1080p", "status": "Queued"},
                {"nzo_id": "d1", "filename": "Deleted.Movie.2024.1080p", "status": "Queued"},
                {"nzo_id": "d2", "filename": "Deleted.Movie.2.2024.1080p", "status": "Queued"},
            ]
        }
        res = run_sab_queue_control_task(
            sab=sab, sab_queue=q, purge_titles={"Deleted Movie (2024)"},
            live_library_titles=set(), enable_purge=True, libraries_ok=True,
            apply_actions=True, reorder_mode="switch", resume_paused=True,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(sab.resumed, ["e3"])
        self.assertEqual(sab.switched, [("e1", 0)])
        self.assertEqual(sab.deleted, [("d1", False)])  # d2 sequel preserved, del_files=False!

    def test_usenet_cleanup_categories_tiered_jit_guard_and_zombie_grace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td) / "complete"
            movies = comp / "movies"
            tv = comp / "tv"
            movies.mkdir(parents=True)
            tv.mkdir(parents=True)

            old_4h = 1000.0
            now = old_4h + 10 * 3600.0
            tmp_dir = movies / "_UNPACK_Old"
            tmp_dir.mkdir()
            os.utime(tmp_dir, (old_4h, old_4h))

            dup_dir = movies / "Dup.Movie.2024.1"
            dup_dir.mkdir()
            dup_vid = dup_dir / "movie.mkv"
            dup_vid.write_bytes(b"ok")
            os.utime(dup_vid, (old_4h, old_4h))
            os.utime(dup_dir, (old_4h, old_4h))

            fresh_inside = movies / "Active.Unpack.2026"
            fresh_inside.mkdir()
            fv = fresh_inside / "part.mkv"
            fv.write_bytes(b"ok")
            os.utime(fresh_inside, (old_4h, old_4h))
            os.utime(fv, (now - 60.0, now - 60.0))  # fresh child file protected!

            imp_old = 1000.0
            now_30h = imp_old + 30 * 3600.0
            imp_dir = movies / "Imported.Film.2024.1080p"
            imp_dir.mkdir()
            iv = imp_dir / "film.mkv"
            iv.write_bytes(b"ok")
            os.utime(iv, (imp_old, imp_old))
            os.utime(imp_dir, (imp_old, imp_old))

            seq_dir = movies / "Imported.Film.2.2024.1080p"
            seq_dir.mkdir()
            sv = seq_dir / "film2.mkv"
            sv.write_bytes(b"ok")
            os.utime(sv, (imp_old, imp_old))
            os.utime(seq_dir, (imp_old, imp_old))

            # Category roots movies/ and tv/ must NEVER be deleted
            r1 = run_usenet_cleanup_task(
                downloads_dir=str(comp), active_titles=set(), mount_ok=True, max_age_hours=72.0,
                now=now, apply_actions=True, tiered_ages=True,
                library_movies=[{"id": 1, "title": "Imported Film", "year": 2024, "hasFile": True}],
                library_series=[],
            )
            self.assertTrue(movies.is_dir())
            self.assertTrue(tv.is_dir())
            self.assertTrue(fresh_inside.exists())
            self.assertFalse(tmp_dir.exists())
            self.assertFalse(dup_dir.exists())
            self.assertEqual({a["reason"] for a in r1["applied"]}, {"temp_prefix", "numeric_dup_suffix"})

            # At 30h, Imported Film is removed while sequel Imported Film 2 is preserved!
            run_usenet_cleanup_task(
                downloads_dir=str(comp), active_titles=set(), mount_ok=True, max_age_hours=72.0,
                now=now_30h, apply_actions=True, tiered_ages=True,
                library_movies=[{"id": 1, "title": "Imported Film", "year": 2024, "hasFile": True}],
                library_series=[],
            )
            self.assertFalse(imp_dir.exists())
            self.assertTrue(seq_dir.exists())

            # JIT guard stops deletion immediately mid-loop
            d1 = movies / "Old.A.1"
            d2 = movies / "Old.B.1"
            for d in (d1, d2):
                d.mkdir()
                f = d / "x.mkv"
                f.write_bytes(b"ok")
                os.utime(f, (imp_old, imp_old))
                os.utime(d, (imp_old, imp_old))
            r_jit = run_usenet_cleanup_task(
                downloads_dir=str(comp), active_titles=set(), mount_ok=True, max_age_hours=72.0,
                now=now_30h, apply_actions=True, tiered_ages=True, guard=_FlakyGuard(ok_calls=1),
            )
            self.assertTrue(r_jit["blocked"])
            self.assertFalse(r_jit["ok"])
            self.assertFalse(d1.exists())
            self.assertTrue(d2.exists())

            # Unlinked SAB queue slots lack authoritative provenance via read-only mode=queue API:
            # always retain (zero deletion, zero actionable proposal), emit read-only diagnostic for obf1 only.
            sab = _SabStub()
            seen_z: set[str] = set()
            slots = [
                {"nzo_id": "obf1", "filename": "AbCdEfGhIjKlMnOp1234", "status": "Queued"},
                {"nzo_id": "proc1", "filename": "Random.Unpack.Name", "status": "Repairing"},
                {"nzo_id": "lib1", "filename": "Known.Movie.2025.1080p", "status": "Queued"},
            ]
            r_z1 = run_usenet_cleanup_task(
                downloads_dir=str(comp), active_titles=set(), mount_ok=True, max_age_hours=72.0,
                now=now_30h, apply_actions=True, sab=sab, sab_slots=slots,
                library_movies=[{"title": "Known Movie"}], library_series=[],
                active_download_ids=set(), seen_obfuscated_zombies=seen_z, cleanup_zombie_slots=True,
            )
            r_z2 = run_usenet_cleanup_task(
                downloads_dir=str(comp), active_titles=set(), mount_ok=True, max_age_hours=72.0,
                now=now_30h, apply_actions=True, sab=sab, sab_slots=slots,
                library_movies=[{"title": "Known Movie"}], library_series=[],
                active_download_ids=set(), seen_obfuscated_zombies=seen_z, cleanup_zombie_slots=True,
            )
            self.assertEqual(sab.deleted, [])
            self.assertEqual(r_z1["proposals"], [])
            self.assertEqual(r_z2["proposals"], [])
            self.assertEqual([a["nzo_id"] for a in r_z2["unmatched_alerts"]], ["obf1"])
            self.assertEqual(r_z2["unmatched_alerts"][0]["action"], "retained_manual_check")
            self.assertEqual(seen_z, set())

    def test_request_healing_ancient_skip_recovered_clear_and_prune(self) -> None:
        now_dt = datetime.datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
        now = now_dt.timestamp()
        breaker = RetryCircuitBreaker(max_retries=2, cooldown_sec=60.0)
        breaker.record_failure("seerr_retry:99", now=now - 10)
        seerr = _SeerrStub({1: {"status": 2}, 2: {"status": 4}})
        reqs = [
            {"id": 1, "status": 4, "createdAt": "2026-06-10T00:00:00Z"},
            {"id": 2, "status": 4, "createdAt": "2026-06-10T00:00:00Z"},
            {"id": 3, "status": 4, "createdAt": "2026-06-01T00:00:00Z"},  # ancient > 3d
        ]
        res = run_request_healing_task(
            seerr=seerr, requests=reqs, breaker=breaker, now=now, apply_actions=True, requests_complete=True
        )
        self.assertEqual(seerr.retried, [1, 2])
        self.assertTrue(res["applied"][0]["recovered"])
        self.assertFalse(res["applied"][1]["recovered"])
        self.assertNotIn("seerr_retry:1", breaker.export())
        self.assertIn("seerr_retry:2", breaker.export())
        self.assertNotIn("seerr_retry:99", breaker.export())

    def test_runtime_end_to_end_wires_new_healing_import_parity_safely(self) -> None:
        synth_secret = "SYNTH_RUNTIME_SECRET_4242"
        calls: list[tuple[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def _send(self, code: int, payload: object) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                p = self.path.split("?", 1)[0]
                if p == "/api":
                    if "mode=queue" in self.path:
                        self._send(200, {"queue": {"slots": [
                            {"nzo_id": "nzo-pack", "filename": "Show.S01E02.1080p", "status": "Extracting", "percentage": "100", "mb": "900"},
                            {"nzo_id": "nzo-a", "filename": "Show.S01E01.1080p", "status": "Queued", "percentage": "0", "mb": "900"},
                        ]}})
                    elif "mode=history" in self.path:
                        self._send(200, {"history": {"slots": []}})
                    elif "mode=get_config" in self.path:
                        self._send(200, {"config": {"misc": {}}})
                    else:
                        calls.append(("GET", self.path))
                        self._send(200, {"status": True})
                elif p == "/api/v3/queue":
                    self._send(200, {"records": [
                        {"id": 1, "downloadId": "nzo-pack", "trackedDownloadState": "importBlocked", "trackedDownloadStatus": "warning", "statusMessages": [{"messages": ["repair failed"]}], "title": "Show S01E02"},
                    ]})
                elif p == "/api/v3/series":
                    self._send(200, [{"id": 7, "title": "Unqueued Show", "monitored": True}])
                elif p == "/api/v3/episode":
                    self._send(200, [{"id": 701, "seasonNumber": 1, "episodeNumber": 1, "monitored": True, "hasFile": False, "airDateUtc": "2020-01-01T00:00:00Z"}])
                elif p == "/api/v3/movie":
                    self._send(200, [])
                elif p == "/api/v3/tag":
                    self._send(200, [])
                elif p == "/api/v1/request":
                    self._send(200, {"results": []})
                elif p == "/Sessions":
                    self._send(200, [])
                else:
                    self._send(404, {})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length).decode("utf-8", errors="ignore")
                calls.append(("POST", f"{self.path}:{body}"))
                self._send(200, {"id": 1})

            def do_DELETE(self) -> None:  # noqa: N802
                calls.append(("DELETE", self.path))
                self._send(200, {})

            def log_message(self, _fmt: str, *_args: object) -> None:
                return

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                data = Path(td) / "data"
                media = Path(td) / "media"
                dl = Path(td) / "complete"
                for d in (data, media, dl):
                    d.mkdir()
                (data / ".mount_ok").write_text("ok\n", encoding="utf-8")
                (media / ".mount_ok").write_text("ok\n", encoding="utf-8")
                base = f"http://127.0.0.1:{port}"
                s = SyncSettings(
                    sonarr_url=base, sonarr_key=f"s-{synth_secret}",
                    radarr_url=base, radarr_key=f"r-{synth_secret}",
                    sabnzbd_url=base, sabnzbd_key=f"b-{synth_secret}",
                    data_dir=str(data), media_dir=str(media), downloads_dir=str(dl),
                    require_separate_device=False,
                    state_file=str(data / "state.json"), heartbeat_file=str(data / "hb"),
                    dry_run=False, fatal_grace_sec=0.0,
                    enable_queue_healing=True, enable_backlog_search=True,
                    backlog_episode_grace_sec=0.0,
                    enable_sab_queue_control=True, enable_force_import=True,
                    enable_orphan_import=True, enable_usenet_cleanup=True,
                )
                # Dry-run produces ZERO mutations
                rt_dry = media_sync.MediaSyncRuntime(s, apply=False)
                out_dry = rt_dry.run_cycle(force_all=True, now_epoch=1_780_000_000.0)
                self.assertEqual(calls, [])
                self.assertEqual(out_dry["queue_issues"], [])  # protected because SAB Extracting!
                self.assertNotIn(synth_secret, json.dumps(out_dry))

                # Apply mode: EpisodeSearch fired (not SeriesSearch), switch used, Extracting slot NOT deleted!
                rt_app = media_sync.MediaSyncRuntime(s, apply=True)
                out_app = rt_app.run_cycle(force_all=True, now_epoch=1_780_000_000.0)
                self.assertEqual([c for c in calls if c[0] == "DELETE"], [])
                self.assertTrue(any('"name": "EpisodeSearch"' in c[1] for c in calls if c[0] == "POST"))
                self.assertFalse(any('"name": "SeriesSearch"' in c[1] for c in calls if c[0] == "POST"))
                self.assertTrue(any("mode=switch" in c[1] for c in calls if c[0] == "GET"))
                self.assertEqual(out_app["tasks"]["queue_healing_sonarr"]["applied"], [])
                self.assertNotIn(synth_secret, json.dumps(out_app))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
