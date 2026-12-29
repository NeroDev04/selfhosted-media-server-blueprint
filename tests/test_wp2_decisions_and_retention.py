"""Targeted regressions for WP-2 decisions, retention/healing refinements, and PR-BASE-02 assertion gaps."""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
TESTS = REPO_ROOT / "tests"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import media_sync  # noqa: E402
from toolkit.sync_auto_retention import run_auto_retention_task  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_media_ops import (  # noqa: E402
    ImportClaimTracker,
    MissingItemTracker,
    RetryCircuitBreaker,
    has_fatal_import_rejection,
)
from toolkit.sync_clients import RequestClient  # noqa: E402
from toolkit.sync_queue import (  # noqa: E402
    TIER_HEAVY,
    TIER_MODERATE,
    TIER_UNLIMITED,
    classify_jellyfin_sessions,
    compute_cpu_iowait,
    plan_throttle_tier,
)
from toolkit.sync_tasks import (  # noqa: E402
    run_orphan_alias_import_task,
    run_queue_healing_task,
    run_sab_queue_control_task,
)
import test_p0_hardening as tp0  # noqa: E402

UTC = datetime.timezone.utc


class _FakeHealArr:
    configured = True

    def __init__(self, records: list[dict], *, remove_ok: bool = True) -> None:
        self.records = records
        self.remove_ok = remove_ok
        self.removed: list[int] = []
        self.commands: list[dict] = []

    def queue(self) -> list[dict]:
        return self.records

    def remove_queue_item(self, qid: int, blocklist: bool = True, skip_redownload: bool = False) -> bool:
        self.removed.append(qid)
        return self.remove_ok

    def post_command(self, cmd: dict) -> bool:
        self.commands.append(cmd)
        return True


class _FakeSabSwitch:
    configured = True

    def __init__(self) -> None:
        self.switched: list[tuple[str, int]] = []
        self.deleted: list[tuple[str, bool]] = []
        self.speed_calls: list[str] = []

    def switch_slot(self, nzo_id: str, pos: int) -> bool:
        self.switched.append((nzo_id, pos))
        return True

    def delete_queue_item(self, nzo_id: str, del_files: bool = False) -> bool:
        self.deleted.append((nzo_id, del_files))
        return True

    def set_speedlimit(self, limit: str) -> bool:
        self.speed_calls.append(limit)
        return True


class TestWP2DecisionsAndRetention(unittest.TestCase):
    def test_pr_dec_01_ssd_emergency_key_removed_with_config_check_warning(self) -> None:
        self.assertFalse(hasattr(SyncSettings(), "ssd_emergency_free_gb"))
        cp_clean = subprocess.run(
            [sys.executable, str(SCRIPTS / "media_sync.py"), "--config-check"],
            env={k: v for k, v in os.environ.items() if k != "SSD_EMERGENCY_FREE_GB"},
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        out_clean = json.loads(cp_clean.stdout)
        self.assertTrue(out_clean["ok"])
        self.assertEqual(out_clean["warnings"], [])

        cp_warn = subprocess.run(
            [sys.executable, str(SCRIPTS / "media_sync.py"), "--config-check"],
            env={**os.environ, "SSD_EMERGENCY_FREE_GB": "25"},
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        out_warn = json.loads(cp_warn.stdout)
        self.assertTrue(out_warn["ok"])
        self.assertTrue(any("SSD_EMERGENCY_FREE_GB" in w for w in out_warn["warnings"]))

    def test_pr_ret_04_fatal_import_terms_avoid_broad_false_positives(self) -> None:
        # Legitimate fatal error phrases still match
        for msg in (
            "Sample",
            "Sample.",
            "Sample | Other note",
            "Sample file detected",
            "Video appears to be a sample",
            "Video stream appears corrupt",
            "Archive is password protected",
            "Archive is password-protected",
            "Requires a password",
            "Incorrect password",
            "Wrong password for archive",
            "Not enough repair blocks",
            "ffmpeg failed with exit code 1",
            "ffprobe exited with error",
            "Unable to parse MediaInfo",
            "mediainfo failed to read header",
            "Unpack failed",
        ):
            self.assertTrue(has_fatal_import_rejection(msg), f"Expected fatal match for: {msg}")

        # Normal titles/informational mentions must NOT trigger fatal blocklist removal
        for benign in (
            "Episode titled Sample Behavior delayed",
            "Movie Password Reset waiting for quality upgrade",
            "Analyzed with ffmpeg cleanly",
            "MediaInfo metadata refreshed",
            "Unknown Series",
        ):
            self.assertFalse(has_fatal_import_rejection(benign), f"Unexpected false positive for: {benign}")

    def test_pr_ret_02_queue_healing_breaker_key_independent_of_qid(self) -> None:
        br = RetryCircuitBreaker()
        s = SyncSettings(fatal_grace_sec=0.0, stuck_deadman_sec=9999.0)

        # Same movieId=55 across volatile qid 101 -> 102 is throttled by breaker
        c1 = _FakeHealArr([{"id": 101, "movieId": 55, "title": "Bad Release", "status": "completed", "trackedDownloadStatus": "warning", "errorMessage": "Video stream appears corrupt"}])
        c2 = _FakeHealArr([{"id": 102, "movieId": 55, "title": "Bad Release", "status": "completed", "trackedDownloadStatus": "warning", "errorMessage": "Video stream appears corrupt"}])
        run_queue_healing_task(app_name="radarr", client=c1, queue_records=c1.records, breaker=br, first_seen={}, settings=s, apply_actions=True, now=1000.0)
        run_queue_healing_task(app_name="radarr", client=c2, queue_records=c2.records, breaker=br, first_seen={}, settings=s, apply_actions=True, now=1010.0)
        self.assertEqual(c1.removed, [101])
        self.assertEqual(c2.removed, [])

        # Different episodeId in Sonarr with same numeric ID=55 is isolated from Radarr
        s1 = _FakeHealArr([{"id": 201, "episodeId": 55, "title": "Show S01E01", "status": "completed", "trackedDownloadStatus": "warning", "errorMessage": "corrupt"}])
        s2 = _FakeHealArr([{"id": 202, "episodeId": 56, "title": "Show S01E02", "status": "completed", "trackedDownloadStatus": "warning", "errorMessage": "corrupt"}])
        run_queue_healing_task(app_name="sonarr", client=s1, queue_records=s1.records, breaker=br, first_seen={}, settings=s, apply_actions=True, now=1010.0)
        run_queue_healing_task(app_name="sonarr", client=s2, queue_records=s2.records, breaker=br, first_seen={}, settings=s, apply_actions=True, now=1010.0)
        self.assertEqual(s1.removed, [201])
        self.assertEqual(s2.removed, [202])

        # remove_queue_item() -> False still backs off via breaker to prevent API hammering
        f1 = _FakeHealArr([{"id": 301, "movieId": 99, "title": "Retry Film", "status": "completed", "trackedDownloadStatus": "warning", "errorMessage": "corrupt"}], remove_ok=False)
        f2 = _FakeHealArr([{"id": 302, "movieId": 99, "title": "Retry Film", "status": "completed", "trackedDownloadStatus": "warning", "errorMessage": "corrupt"}], remove_ok=False)
        r_fail = run_queue_healing_task(app_name="radarr", client=f1, queue_records=f1.records, breaker=br, first_seen={}, settings=s, apply_actions=True, now=1000.0)
        run_queue_healing_task(app_name="radarr", client=f2, queue_records=f2.records, breaker=br, first_seen={}, settings=s, apply_actions=True, now=1005.0)
        self.assertFalse(r_fail["ok"])
        self.assertEqual(f1.removed, [301])
        self.assertEqual(f2.removed, [])

    def test_pr_dec_03_sab_queue_control_ep_map_without_se_targets_and_aliases(self) -> None:
        sab = _FakeSabSwitch()
        q = {
            "slots": [
                {"nzo_id": "n2", "filename": "ObfuscatedJobB", "status": "Queued"},
                {"nzo_id": "n1", "filename": "ObfuscatedJobA", "status": "Queued"},
                {"nzo_id": "amb", "filename": "ObfuscatedUnknown", "status": "Queued"},
            ]
        }
        # Dry-run produces 0 SAB mutations
        r_dry = run_sab_queue_control_task(
            sab=sab, sab_queue=q, apply_actions=False, reorder_mode="switch",
            episode_by_nzo={"n2": 2, "n1": 1, "amb": 3},
            season_by_nzo={"n2": 1, "n1": 1},
            series_title_by_nzo={"n2": "Example Series", "n1": "Example Series"},
            active_target_nzos={"n1"},
        )
        self.assertEqual(sab.switched, [])
        self.assertEqual(r_dry["proposals"][0]["nzo_id"], "n1")
        self.assertEqual(r_dry["proposals"][0]["position"], 0)

        # Apply with full (series, season, episode) switches n1 to position 0; amb (missing season/series) skipped
        r_app = run_sab_queue_control_task(
            sab=sab, sab_queue=q, apply_actions=True, reorder_mode="switch",
            episode_by_nzo={"n2": 2, "n1": 1, "amb": 3},
            season_by_nzo={"n2": 1, "n1": 1},
            series_title_by_nzo={"n2": "Example Series", "n1": "Example Series"},
            active_target_nzos={"n1"},
        )
        self.assertTrue(r_app["ok"])
        self.assertEqual(sab.switched, [("n1", 0)])

        # Without active_target_nzos, sequential reorder still works via ep_map even without SxxEyy token
        sab2 = _FakeSabSwitch()
        run_sab_queue_control_task(
            sab=sab2, sab_queue=q, apply_actions=True, reorder_mode="switch",
            episode_by_nzo={"n2": 2, "n1": 1},
            season_by_nzo={"n2": 1, "n1": 1},
            series_title_by_nzo={"n2": "Example Series", "n1": "Example Series"},
            active_target_nzos=None,
        )
        self.assertEqual(sab2.switched, [("n1", 0)])

        # Runtime expands live_lib_titles with series_aliases so originalTitle protects against false purge
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            data = d / "data"
            media = data / "media"
            media.mkdir(parents=True)
            (data / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (media / ".mount_ok").write_text("ok\n", encoding="utf-8")
            s = SyncSettings(
                radarr_url="http://127.0.0.1:17878", radarr_key="k",
                sonarr_url="http://127.0.0.1:18989", sonarr_key="k",
                sabnzbd_url="http://127.0.0.1:18080", sabnzbd_key="k",
                jellyfin_url="http://127.0.0.1:18096", jellyfin_key="k",
                data_dir=str(data), media_dir=str(media), require_separate_device=False,
                state_file=str(d / "st.json"), heartbeat_file=str(d / "hb"),
                dry_run=False, enable_sab_queue_control=True, sab_purge_deleted=True,
            )
            rt = media_sync.MediaSyncRuntime(s, apply=True, write_heartbeat=False)
            rt._recovery_log = [{"title": "Original Alias Film (2024)"}, {"title": "Truly Removed Movie (2022)"}]
            rt.jellyfin.sessions = mock.Mock(return_value=[{
                "NowPlayingItem": {
                    "Type": "Episode",
                    "SeriesId": "jf-ser-777",
                    "ParentIndexNumber": 1,
                    "IndexNumber": 1,
                    # Colliding episode-level Tvdb must NOT be used directly!
                    "ProviderIds": {"Tvdb": "99999"},
                }
            }])
            rt.jellyfin.items = mock.Mock(return_value=[
                {"Id": "jf-ser-777", "Type": "Series", "ProviderIds": {"Tvdb": "777"}}
            ])
            rt.radarr.library = mock.Mock(return_value=[{"id": 1, "title": "Localized Title", "originalTitle": "Original Alias Film"}])
            rt.radarr.queue = mock.Mock(return_value=[])
            rt.sonarr.library = mock.Mock(return_value=[])
            rt.sonarr.queue = mock.Mock(return_value=[
                {
                    "downloadId": "n-next",
                    "series": {"title": "Show", "tvdbId": 777},
                    "episode": {"seasonNumber": 1, "episodeNumber": 2},
                },
                {
                    "downloadId": "n-collision",
                    "series": {"title": "Other", "tvdbId": 99999},
                    "episode": {"seasonNumber": 1, "episodeNumber": 2},
                },
                # Duplicate downloadId with conflicting episodeNumber must be dropped safely
                {"downloadId": "n-dup", "series": {"title": "Pack", "tvdbId": 555}, "episode": {"seasonNumber": 1, "episodeNumber": 1}},
                {"downloadId": "n-dup", "series": {"title": "Pack", "tvdbId": 555}, "episode": {"seasonNumber": 1, "episodeNumber": 2}},
            ])
            rt.sab.queue = mock.Mock(return_value={"slots": [
                {"nzo_id": "n-other", "filename": "Other.Show.S01E01.1080p", "status": "Queued"},
                {"nzo_id": "n-next", "filename": "ObfuscatedNextEp", "status": "Queued"},
                {"nzo_id": "n-collision", "filename": "ObfuscatedCollision", "status": "Queued"},
                {"nzo_id": "n-alias", "filename": "Original.Alias.Film.2024.1080p", "status": "Queued"},
                {"nzo_id": "n-gone", "filename": "Truly.Removed.Movie.2022.1080p", "status": "Queued"},
            ]})
            rt.sab.get_misc_config = mock.Mock(return_value={})
            rt.sab.delete_queue_item = mock.Mock(return_value=True)
            rt.sab.switch_slot = mock.Mock(return_value=True)
            rt.sab.resume_slot = mock.Mock(return_value=True)
            rt.sab.set_speedlimit = mock.Mock(return_value=True)
            rt.run_cycle(force_all=True, now_epoch=2000.0)
            # Alias-protected movie MUST NOT be deleted; truly removed movie MUST be deleted via delete_queue_item
            rt.sab.delete_queue_item.assert_called_once_with("n-gone", del_files=False)
            # Parent SeriesId resolution prioritizes n-next, never colliding episode-level Tvdb 99999
            rt.sab.switch_slot.assert_any_call("n-next", 0)
            self.assertFalse(any(c.args[0] == "n-collision" for c in rt.sab.switch_slot.call_args_list))

    def test_pr_ret_01_exhausted_alert_fallthrough_and_stage1_resume_persist(self) -> None:
        now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            mf = media / "m.mkv"
            mf.write_bytes(b"m")
            movies = [{"id": 1, "title": "Old Film", "tmdbId": 42, "hasFile": True, "path": str(media), "tags": [],
                       "movieFile": {"path": str(mf), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"}}]

            # (a) Stage 3 + candidate dropped in JIT -> exhausted_alert + sab.pause() once
            gs: dict = {"emergency_stage": 0, "sab_paused_by_guardian": False}
            sab_ok = tp0._FakeSab(pause_result=True)
            ar = run_auto_retention_task(
                radarr=tp0._FakeRadarr(movies), sonarr=tp0._FakeSonarr([], {}, {}), jellyfin=tp0._FakeJellyfin(),
                maintainerr=tp0._FakeMaint(), seerr=tp0._FakeSeerr(), sab=sab_ok, guard=tp0._FakeGuard(),
                settings=tp0._opt_in_settings(media), seerr_requests=[], total_bytes=100, used_bytes=97,
                active_terms=set(), guardian_state=gs, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                refresh_active_terms_fn=lambda: {"Old Film"},
            )
            self.assertEqual(ar["deleted"], [])
            self.assertIsInstance(ar.get("exhausted_alert"), dict)
            self.assertTrue(ar["pause_downloader"])
            self.assertTrue(gs["sab_paused_by_guardian"])
            self.assertEqual(sab_ok.paused, 1)

            # (b) sab.pause() -> False must NOT set sab_paused_by_guardian
            gs_fail: dict = {"emergency_stage": 0, "sab_paused_by_guardian": False}
            sab_no = tp0._FakeSab(pause_result=False)
            run_auto_retention_task(
                radarr=tp0._FakeRadarr(movies), sonarr=tp0._FakeSonarr([], {}, {}), jellyfin=tp0._FakeJellyfin(),
                maintainerr=tp0._FakeMaint(), seerr=tp0._FakeSeerr(), sab=sab_no, guard=tp0._FakeGuard(),
                settings=tp0._opt_in_settings(media), seerr_requests=[], total_bytes=100, used_bytes=97,
                active_terms=set(), guardian_state=gs_fail, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                refresh_active_terms_fn=lambda: {"Old Film"},
            )
            self.assertFalse(gs_fail["sab_paused_by_guardian"])

            # (c) Blocked JIT check must NOT trigger false exhausted_alert or pause
            gs_blk: dict = {"emergency_stage": 0, "sab_paused_by_guardian": False}
            sab_blk = tp0._FakeSab(pause_result=True)
            ar_blk = run_auto_retention_task(
                radarr=tp0._FakeRadarr(movies), sonarr=tp0._FakeSonarr([], {}, {}), jellyfin=tp0._FakeJellyfin(),
                maintainerr=tp0._FakeMaint(), seerr=tp0._FakeSeerr(), sab=sab_blk, guard=tp0._FakeGuard(),
                settings=tp0._opt_in_settings(media), seerr_requests=[], total_bytes=100, used_bytes=97,
                active_terms=set(), guardian_state=gs_blk, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                refresh_active_terms_fn=lambda: None,
            )
            self.assertTrue(ar_blk["blocked"])
            self.assertNotIn("exhausted_alert", ar_blk)
            self.assertEqual(sab_blk.paused, 0)

            # (d) Stage 1/2 sab.resume() -> True persists immediately
            persists: list[int] = []
            gs_res = {"emergency_stage": 3, "sab_paused_by_guardian": True}
            sab_res = tp0._FakeSab(resume_result=True)
            rad_e = mock.Mock(configured=True)
            rad_e.library.return_value = []
            rad_e.tags.return_value = {}
            ar_res = run_auto_retention_task(
                radarr=rad_e, sonarr=tp0._FakeSonarr([], {}, {}), jellyfin=tp0._FakeJellyfin(),
                maintainerr=tp0._FakeMaint(), seerr=tp0._FakeSeerr(), sab=sab_res, guard=tp0._FakeGuard(),
                settings=tp0._opt_in_settings(media), seerr_requests=[], total_bytes=100, used_bytes=82,
                active_terms=set(), guardian_state=gs_res, persist_state_fn=lambda: persists.append(1) or True,
                apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertEqual(ar_res["stage"], 1)
            self.assertFalse(gs_res["sab_paused_by_guardian"])
            self.assertGreaterEqual(len(persists), 1)
            self.assertTrue(ar_res["resumed_downloader"])

    def test_pr_ret_03_sab_throttle_skips_mutation_when_storage_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            s = SyncSettings(
                sabnzbd_url="http://127.0.0.1:18080", sabnzbd_key="k",
                jellyfin_url="http://127.0.0.1:18096", jellyfin_key="k",
                data_dir=str(d / "missing_data"), media_dir=str(d / "missing_media"),
                require_separate_device=False, state_file=str(d / "st.json"), heartbeat_file=str(d / "hb"),
                dry_run=False, sab_throttle_enabled=True,
            )
            rt = media_sync.MediaSyncRuntime(s, apply=True, write_heartbeat=False)
            rt.sab.queue = mock.Mock(return_value={"slots": [{"nzo_id": "1", "filename": "Job"}]})
            rt.sab.get_misc_config = mock.Mock(return_value={})
            rt.sab.set_speedlimit = mock.Mock(return_value=True)
            rt.jellyfin.sessions = mock.Mock(return_value=[{
                "PlayState": {"PlayMethod": "Transcode", "IsPaused": False},
                "TranscodingInfo": {"IsVideoDirect": False},
                "RemoteEndPoint": "198.51.100.10",
            }])
            res = rt.run_cycle(force_all=True, now_epoch=1000.0)
            self.assertFalse(res["mount_ok"])
            self.assertEqual(res["throttle"]["reason"], "storage_blocked")
            rt.sab.set_speedlimit.assert_not_called()

    def test_base02_storage_strategy_ordering_partial_cooldown_and_dryrun_flags(self) -> None:
        now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            for name in ("fav_stream.mkv", "fav_idle.mkv", "keep_idle.mkv"):
                (media / name).write_bytes(b"m")
            movies = [
                {"id": 1, "title": "Fav Stream", "tmdbId": 10, "hasFile": True, "path": str(media), "tags": [],
                 "movieFile": {"path": str(media / "fav_stream.mkv"), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"}},
                {"id": 2, "title": "Fav Idle", "tmdbId": 11, "hasFile": True, "path": str(media), "tags": [],
                 "movieFile": {"path": str(media / "fav_idle.mkv"), "size": 100, "dateAdded": "2025-01-02T00:00:00Z"}},
                {"id": 3, "title": "Keep Idle", "tmdbId": 12, "hasFile": True, "path": str(media), "tags": [7],
                 "movieFile": {"path": str(media / "keep_idle.mkv"), "size": 100, "dateAdded": "2025-01-03T00:00:00Z"}},
            ]
            jf = tp0._FakeJellyfin(
                watch_items={"u1": [
                    {"Type": "Movie", "Id": "jf-1", "ProviderIds": {"Tmdb": "10"}, "UserData": {"IsFavorite": True}},
                    {"Type": "Movie", "Id": "jf-2", "ProviderIds": {"Tmdb": "11"}, "UserData": {"IsFavorite": True}},
                ]},
                sessions=[{"NowPlayingItem": {"Id": "jf-1", "Name": "Fav Stream", "ProviderIds": {"Tmdb": "10"}}}],
            )
            rad = tp0._FakeRadarr(movies, tags={7: "keep"})
            s3 = _opt_in_settings_override(media, stage3_delete_favorites=True)
            # Run 1: idle favorite (Tier 10) deleted BEFORE keep-tagged movie (Tier 11)
            r1 = run_auto_retention_task(
                radarr=rad, sonarr=tp0._FakeSonarr([], {}, {}), jellyfin=jf,
                maintainerr=tp0._FakeMaint(), seerr=tp0._FakeSeerr(), sab=tp0._FakeSab(), guard=tp0._FakeGuard(),
                settings=s3, seerr_requests=[], total_bytes=100, used_bytes=97, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertEqual([x["id"] for x in r1["deleted"]], [2])
            # Run 2: keep-tagged movie deleted while actively streaming favorite remains protected
            rad._movies = [m for m in rad._movies if m["id"] != 2]
            r2 = run_auto_retention_task(
                radarr=rad, sonarr=tp0._FakeSonarr([], {}, {}), jellyfin=jf,
                maintainerr=tp0._FakeMaint(), seerr=tp0._FakeSeerr(), sab=tp0._FakeSab(), guard=tp0._FakeGuard(),
                settings=s3, seerr_requests=[], total_bytes=100, used_bytes=97, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1100.0,
            )
            self.assertEqual([x["id"] for x in r2["deleted"]], [3])
            self.assertEqual(r2["stats"]["active_stream"], 1)

            # Dry-run keeps emergency_active=False and sab_paused_by_guardian=False
            gs_dry: dict = {"emergency_stage": 0, "emergency_active": False, "sab_paused_by_guardian": False}
            run_auto_retention_task(
                radarr=tp0._FakeRadarr([]), sonarr=tp0._FakeSonarr([], {}, {}), jellyfin=tp0._FakeJellyfin(),
                maintainerr=tp0._FakeMaint(), seerr=tp0._FakeSeerr(), sab=tp0._FakeSab(), guard=tp0._FakeGuard(),
                settings=tp0._opt_in_settings(media), seerr_requests=[], total_bytes=100, used_bytes=97,
                active_terms=set(), guardian_state=gs_dry, apply_actions=False, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertFalse(gs_dry["emergency_active"])
            self.assertFalse(gs_dry["sab_paused_by_guardian"])

            # Partial season delete sets failed_cooldowns and does NOT delete Seerr request
            f0 = media / "ep1.mkv"
            f1 = media / "ep2.mkv"
            f0.write_bytes(b"e")
            f1.write_bytes(b"e")
            series = [{"id": 20, "title": "Part Show", "tvdbId": 200, "tmdbId": 300, "path": str(media), "tags": [],
                       "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}]}]
            eps = {20: [
                {"id": 1, "seriesId": 20, "seasonNumber": 1, "episodeFileId": 1001, "monitored": True},
                {"id": 2, "seriesId": 20, "seasonNumber": 1, "episodeFileId": 1002, "monitored": True},
                {"id": 3, "seriesId": 20, "seasonNumber": 2, "episodeFileId": 1003, "monitored": True},
            ]}
            efiles = {20: [
                {"id": 1001, "seasonNumber": 1, "path": str(f0), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
                {"id": 1002, "seasonNumber": 1, "path": str(f1), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
                {"id": 1003, "seasonNumber": 2, "path": str(f1), "size": 100, "dateAdded": "2026-03-20T00:00:00Z"},
            ]}
            son_p = tp0._FakeSonarr(series, eps, efiles)
            son_p.delete_episode_file = mock.Mock(side_effect=lambda fid: fid != 1002)
            seerr_p = tp0._FakeSeerr(configured=True)
            gs_p: dict = {}
            r_pf = run_auto_retention_task(
                radarr=tp0._FakeRadarr([]), sonarr=son_p, jellyfin=tp0._FakeJellyfin(),
                maintainerr=tp0._FakeMaint(), seerr=seerr_p, sab=tp0._FakeSab(), guard=tp0._FakeGuard(),
                settings=tp0._opt_in_settings(media),
                seerr_requests=[{"id": 77, "type": "tv", "status": 5, "media": {"id": 9, "tmdbId": 300, "tvdbId": 200, "status": 5}, "seasons": [{"seasonNumber": 1}]}],
                total_bytes=100, used_bytes=85, active_terms=set(), guardian_state=gs_p,
                apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_pf["partial_failure"])
            self.assertEqual(r_pf["deleted"], [])
            self.assertTrue(gs_p.get("failed_cooldowns"))
            self.assertEqual(seerr_p.deleted_reqs, [])

            # Absent tmdb_id requester lookup returns unknown (no admin fallback)
            fake_http = mock.Mock()
            fake_http.request.return_value = (200, {"pageInfo": {"results": 0}, "results": []}, None)
            rc_cli = RequestClient("http://127.0.0.1:5055", "k", http=fake_http)
            seerr_info = rc_cli.requester_and_status(tmdb_id=999999)
            self.assertIsNone(seerr_info.get("name"))
            self.assertIsNone(seerr_info.get("jellyfin_user_id"))
            self.assertFalse(seerr_info.get("approved"))

    def test_base02_sab_throttle_directstream_stepdown_and_cpu_hysteresis(self) -> None:
        # DirectStream audio is NOT treated as video transcode
        st_ds = classify_jellyfin_sessions([{
            "NowPlayingItem": {"Type": "Movie", "Id": "jf-ds"},
            "PlayState": {"PlayMethod": "DirectStream", "IsPaused": False},
            "RemoteEndPoint": "198.51.100.20",
        }])
        self.assertFalse(st_ds.video_transcode)
        self.assertTrue(st_ds.remote_active)

        s = SyncSettings(sab_throttle_moderate_limit="25M", sab_throttle_heavy_limit="10M")
        # Step-down heavy -> moderate after cooldown when only remote DirectPlay remains
        d_hold = plan_throttle_tier(TIER_HEAVY, st_ds, 10.0, 2.0, s, high_load_streak=0, cooldown_elapsed=False)
        self.assertEqual(d_hold.tier, TIER_HEAVY)
        d_down = plan_throttle_tier(TIER_HEAVY, st_ds, 10.0, 2.0, s, high_load_streak=0, cooldown_elapsed=True)
        self.assertEqual((d_down.tier, d_down.limit), (TIER_MODERATE, "25M"))

        # CPU hysteresis band holds moderate between cpu_low (60) and cpu_high (80)
        st_idle = classify_jellyfin_sessions([])
        d_band = plan_throttle_tier(TIER_MODERATE, st_idle, 70.0, 2.0, s, high_load_streak=0, cooldown_elapsed=True)
        self.assertEqual(d_band.tier, TIER_MODERATE)
        d_drop = plan_throttle_tier(TIER_MODERATE, st_idle, 50.0, 2.0, s, high_load_streak=0, cooldown_elapsed=True)
        self.assertEqual(d_drop.tier, TIER_UNLIMITED)

        # /proc/stat delta calculation handles calm tick
        cpu_pct, io_pct = compute_cpu_iowait((100, 0, 100, 700, 100, 0, 0, 0), (110, 0, 110, 770, 110, 0, 0, 0))
        self.assertAlmostEqual(cpu_pct or 0.0, 20.0, places=1)
        self.assertAlmostEqual(io_pct or 0.0, 10.0, places=1)

    def test_base02_orphan_prescan_sample_claim_race_and_missing_tracker_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td) / "complete"
            mov_dir = comp / "movies" / "Example.Movie.2024"
            mov_dir.mkdir(parents=True)
            vid = mov_dir / "Example.Movie.2024.mkv"
            vid.write_bytes(b"v" * 1024)

            arr = mock.Mock(configured=True)
            lib = [{"id": 1, "title": "Example Movie", "year": 2024, "hasFile": False}]
            arr.manual_import_candidates.return_value = [
                {"path": str(mov_dir / "sample-clip.mkv"), "size": 100 * 1024 * 1024, "rejections": [{"reason": "Sample file"}]}
            ]

            # 1) Fresh folder within settle window -> 0 API calls
            r_fresh = run_orphan_alias_import_task(
                app_name="radarr", client=arr, library_items=lib, active_titles=set(),
                downloads_dir=str(comp), mount_ok=True, claims=ImportClaimTracker(),
                apply_actions=True, settle_sec=300.0, now=os.path.getmtime(mov_dir) + 10.0,
            )
            self.assertEqual(r_fresh["applied"], [])
            arr.manual_import_candidates.assert_not_called()

            # 2) Settled sample rejection -> never imports
            old_t = 1000.0
            os.utime(vid, (old_t, old_t))
            os.utime(mov_dir, (old_t, old_t))
            r_samp = run_orphan_alias_import_task(
                app_name="radarr", client=arr, library_items=lib, active_titles=set(),
                downloads_dir=str(comp), mount_ok=True, claims=ImportClaimTracker(),
                apply_actions=True, settle_sec=10.0, now=old_t + 60.0,
            )
            self.assertEqual(r_samp["applied"], [])
            arr.post_command.assert_not_called()

            # 3) Cross-task claim race: ForceImport claim blocks orphan_alias_import until released
            claims = ImportClaimTracker()
            norm_vid = os.path.normpath(str(vid))
            arr.manual_import_candidates.return_value = [
                {"path": str(vid), "size": 100 * 1024 * 1024, "movie": {"id": 1}, "rejections": [], "quality": {"quality": {"id": 1}}}
            ]
            arr.post_command.return_value = True
            self.assertTrue(claims.claim(norm_vid, now=old_t + 60.0))
            run_orphan_alias_import_task(
                app_name="radarr", client=arr, library_items=lib, active_titles=set(),
                downloads_dir=str(comp), mount_ok=True, claims=claims,
                apply_actions=True, settle_sec=10.0, now=old_t + 65.0,
            )
            arr.post_command.assert_not_called()
            claims.release(norm_vid)
            r_unclaimed = run_orphan_alias_import_task(
                app_name="radarr", client=arr, library_items=lib, active_titles=set(),
                downloads_dir=str(comp), mount_ok=True, claims=claims,
                apply_actions=True, settle_sec=10.0, now=old_t + 70.0,
            )
            self.assertEqual(len(r_unclaimed["applied"]), 1)

        # MissingItemTracker last_seen TTL prune (backwards compatible with legacy {first_seen, count})
        tr = MissingItemTracker(min_cycles=2, min_sec=60.0)
        tr.load({"legacy": {"first_seen": 100.0, "count": 1}, "null_last": {"first_seen": 950.0, "last_seen": None, "count": 1}})
        tr.observe("active", present=False, now=950.0)
        pruned = tr.prune(max_age_sec=300.0, now=1000.0)
        self.assertEqual(pruned, 1)
        exported = tr.export()
        self.assertNotIn("legacy", exported)
        self.assertIn("null_last", exported)
        self.assertIn("active", exported)
        self.assertEqual(exported["active"]["last_seen"], 950.0)

    def test_bp98_missing_tracker_runtime_prune_guards_and_restart(self) -> None:
        now = 200_000.0
        seeded_missing = {
            "radarr:99999:stale": {"first_seen": 50.0, "last_seen": 100.0, "count": 1},
            "radarr:99998:legacy_stale": {"first_seen": 100.0, "count": 1},
            "radarr:99997:null_last_stale": {"first_seen": 100.0, "last_seen": None, "count": 1},
            "radarr:10001:fresh": {"first_seen": now - 400.0, "last_seen": now - 300.0, "count": 2},
            "radarr:10002:future_clock": {"first_seen": now - 10.0, "last_seen": now + 7200.0, "count": 1},
            "radarr:10003:corrupt_str": {"first_seen": 100.0, "last_seen": "bad", "count": 1},
            "radarr:10004:corrupt_bool": {"first_seen": 100.0, "last_seen": True, "count": 1},
            "radarr:10005:corrupt_nan": {"first_seen": 100.0, "last_seen": float("nan"), "count": 1},
        }
        # Direct prune() safety on non-finite / bool inputs
        tr = MissingItemTracker(min_cycles=2, min_sec=60.0)
        tr.load(seeded_missing)
        self.assertEqual(tr.prune(float("nan"), now=now), 0)
        self.assertEqual(tr.prune(float("inf"), now=now), 0)
        self.assertEqual(tr.prune(True, now=now), 0)  # type: ignore[arg-type]
        self.assertEqual(tr.prune(300.0, now=float("nan")), 0)
        self.assertEqual(tr.prune(300.0, now=True), 0)  # type: ignore[arg-type]
        self.assertEqual(len(tr.export()), len(seeded_missing))

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            data = d / "data"
            media = data / "media"
            media.mkdir(parents=True)
            (data / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (media / ".mount_ok").write_text("ok\n", encoding="utf-8")
            st_file = d / "ms.json"
            hb_file = d / "hb"

            def _seed_state() -> None:
                st_file.write_text(json.dumps({"missing_items": seeded_missing}, allow_nan=True), encoding="utf-8")

            def _missing_snapshot() -> str:
                raw = json.loads(st_file.read_text(encoding="utf-8"))["missing_items"]
                return json.dumps(raw, sort_keys=True, allow_nan=True)

            expected_seeded = json.dumps(seeded_missing, sort_keys=True, allow_nan=True)

            def _make_settings(**overrides) -> SyncSettings:
                base = SyncSettings(
                    data_dir=str(data),
                    media_dir=str(media),
                    require_separate_device=False,
                    state_file=str(st_file),
                    heartbeat_file=str(hb_file),
                    dry_run=False,
                    enable_deletion_sync=False,
                )
                import dataclasses
                return dataclasses.replace(base, **overrides)

            # 1) Dry-run is 100% read-only: no prune and ms.json stays byte-for-byte identical
            _seed_state()
            before_dry = st_file.read_bytes()
            rt_dry = media_sync.MediaSyncRuntime(_make_settings(dry_run=True), apply=False, write_heartbeat=False)
            res_dry = rt_dry.run_cycle(force_all=True, now_epoch=now)
            self.assertNotIn("missing_tracker_pruned", res_dry)
            self.assertEqual(st_file.read_bytes(), before_dry)
            self.assertIn("radarr:99999:stale", rt_dry._missing_tracker.export())

            # 2) Storage blocked (missing canary) -> 0 pruned, persisted missing_items unchanged
            _seed_state()
            (media / ".mount_ok").unlink()
            rt_mnt = media_sync.MediaSyncRuntime(_make_settings(), apply=True, write_heartbeat=False)
            res_mnt = rt_mnt.run_cycle(force_all=True, now_epoch=now)
            self.assertFalse(res_mnt["mount_ok"])
            self.assertNotIn("missing_tracker_pruned", res_mnt)
            self.assertEqual(_missing_snapshot(), expected_seeded)
            self.assertIn("radarr:99999:stale", rt_mnt._missing_tracker.export())
            (media / ".mount_ok").write_text("ok\n", encoding="utf-8")

            # 3) deletion_sync blocked (Radarr library unavailable) -> 0 pruned, persisted missing_items unchanged
            _seed_state()
            rt_blk = media_sync.MediaSyncRuntime(
                _make_settings(
                    radarr_url="http://127.0.0.1:17878",
                    radarr_key="k",
                    enable_deletion_sync=True,
                    retention_delete_enabled=True,
                ),
                apply=True,
                write_heartbeat=False,
            )
            rt_blk.radarr.library = mock.Mock(return_value=None)
            rt_blk.radarr.tags = mock.Mock(return_value={})
            rt_blk.radarr.queue = mock.Mock(return_value=[])
            res_blk = rt_blk.run_cycle(force_all=True, now_epoch=now)
            self.assertTrue(res_blk["tasks"]["deletion_sync"]["blocked"])
            self.assertNotIn("missing_tracker_pruned", res_blk)
            self.assertEqual(_missing_snapshot(), expected_seeded)
            self.assertIn("radarr:99999:stale", rt_blk._missing_tracker.export())

            # 4) deletion_sync exception -> 0 pruned, persisted missing_items unchanged
            _seed_state()
            rt_exc = media_sync.MediaSyncRuntime(
                _make_settings(
                    radarr_url="http://127.0.0.1:17878",
                    radarr_key="k",
                    enable_deletion_sync=True,
                    retention_delete_enabled=True,
                ),
                apply=True,
                write_heartbeat=False,
            )
            rt_exc.radarr.queue = mock.Mock(return_value=[])
            rt_exc.radarr.library = mock.Mock(return_value=[])
            rt_exc.radarr.tags = mock.Mock(return_value={})
            with mock.patch.object(media_sync, "run_deletion_sync_task", side_effect=RuntimeError("boom")):
                res_exc = rt_exc.run_cycle(force_all=True, now_epoch=now)
            self.assertTrue(any("deletion_sync" in e for e in res_exc["errors"]))
            self.assertNotIn("missing_tracker_pruned", res_exc)
            self.assertEqual(_missing_snapshot(), expected_seeded)

            # 5) Healthy apply cycle (enable_deletion_sync=True) preserves active debouncing item,
            #    prunes stale + legacy entries, performs zero deletes/unmonitors, and persists across restart.
            _seed_state()
            rt_ok = media_sync.MediaSyncRuntime(
                _make_settings(
                    radarr_url="http://127.0.0.1:17878",
                    radarr_key="k",
                    enable_deletion_sync=True,
                    retention_delete_enabled=True,
                    deletion_missing_min_cycles=5,
                    deletion_missing_min_sec=300.0,
                ),
                apply=True,
                write_heartbeat=False,
            )
            missing_movie_path = media / "movies" / "MissingFilm"
            rt_ok.radarr.library = mock.Mock(return_value=[
                {"id": 42, "title": "Missing Film", "hasFile": True, "path": str(missing_movie_path), "tags": [],
                 "movieFile": {"id": 420, "path": str(missing_movie_path / "film.mkv")}},
            ])
            rt_ok.radarr.tags = mock.Mock(return_value={})
            rt_ok.radarr.queue = mock.Mock(return_value=[])
            rt_ok.radarr.delete_movie = mock.Mock(return_value=True)
            rt_ok.radarr.unmonitor_movie = mock.Mock(return_value=True)
            res_ok = rt_ok.run_cycle(force_all=True, now_epoch=now)
            self.assertTrue(res_ok["tasks"]["deletion_sync"]["ok"])
            self.assertFalse(res_ok["tasks"]["deletion_sync"]["blocked"])
            self.assertEqual(res_ok["missing_tracker_pruned"], 3)
            rt_ok.radarr.delete_movie.assert_not_called()
            rt_ok.radarr.unmonitor_movie.assert_not_called()
            self.assertEqual(res_ok["tasks"]["deletion_sync"]["applied"], [])

            persisted = json.loads(st_file.read_text(encoding="utf-8"))["missing_items"]
            for gone in ("radarr:99999:stale", "radarr:99998:legacy_stale", "radarr:99997:null_last_stale"):
                self.assertNotIn(gone, persisted)
            for kept in (
                "radarr:42",
                "radarr:10001:fresh",
                "radarr:10002:future_clock",
                "radarr:10003:corrupt_str",
                "radarr:10004:corrupt_bool",
                "radarr:10005:corrupt_nan",
            ):
                self.assertIn(kept, persisted)
            self.assertEqual(persisted["radarr:42"]["count"], 1)
            self.assertEqual(persisted["radarr:42"]["last_seen"], now)

            # Restart reloads pruned state from ms.json
            rt_restart = media_sync.MediaSyncRuntime(_make_settings(), apply=True, write_heartbeat=False)
            reloaded = rt_restart._missing_tracker.export()
            self.assertNotIn("radarr:99999:stale", reloaded)
            self.assertIn("radarr:42", reloaded)
            self.assertIn("radarr:10001:fresh", reloaded)

            # 6) Healthy apply cycle with default enable_deletion_sync=False also prunes BP97 repro
            _seed_state()
            rt_def = media_sync.MediaSyncRuntime(_make_settings(enable_deletion_sync=False), apply=True, write_heartbeat=False)
            res_def = rt_def.run_cycle(force_all=True, now_epoch=now)
            self.assertEqual(res_def["missing_tracker_pruned"], 3)
            persisted_def = json.loads(st_file.read_text(encoding="utf-8"))["missing_items"]
            self.assertNotIn("radarr:99999:stale", persisted_def)
            self.assertIn("radarr:10001:fresh", persisted_def)

            # 7) Non-due consistency cycle does NOT prune stale entries
            _seed_state()
            rt_cad = media_sync.MediaSyncRuntime(_make_settings(enable_deletion_sync=False), apply=True, write_heartbeat=False)
            rt_cad._consistency_cadence._last = 1e18
            res_cad = rt_cad.run_cycle(force_all=False, now_epoch=now)
            self.assertNotIn("missing_tracker_pruned", res_cad)
            self.assertIn("radarr:99999:stale", json.loads(st_file.read_text(encoding="utf-8"))["missing_items"])


def _opt_in_settings_override(media: Path, **kw) -> SyncSettings:
    base = tp0._opt_in_settings(media)
    import dataclasses
    return dataclasses.replace(base, **kw)


if __name__ == "__main__":
    unittest.main()
