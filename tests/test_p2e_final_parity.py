"""P2-E final MediaSync parity regression and loopback HTTP integration tests."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.parse

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import media_sync  # noqa: E402
from toolkit.sync_clients import ArrApiClient, DownloaderClient, JellyfinApiClient  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_pipeline_cards import JellyfinPipelineInspector  # noqa: E402
from toolkit.sync_queue import TIER_HEAVY, TIER_MODERATE, TIER_UNLIMITED  # noqa: E402
from toolkit.sync_tasks import (  # noqa: E402
    run_deletion_sync_task,
    run_sab_tuning_apply_task,
    run_unfound_movies_task,
)


class _LoopbackServer:
    def __init__(self, handler_fn) -> None:
        self._fn = handler_fn
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                code, body = outer._fn("GET", self.path)
                out = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *_a) -> None:
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)


class P2EFinalParityTests(unittest.TestCase):
    def test_sab_resume_and_delete_send_output_json(self) -> None:
        # Maps to Ref test_overhaul.py::test_sab_resume_and_delete_send_output_json
        seen_qs: list[dict[str, list[str]]] = []

        def _handle(_method: str, path: str):
            parsed = urllib.parse.urlparse(path)
            seen_qs.append(urllib.parse.parse_qs(parsed.query))
            return 200, {"status": True}

        srv = _LoopbackServer(_handle)
        try:
            sab = DownloaderClient(srv.url, "synth-sab")
            self.assertTrue(sab.resume())
            self.assertTrue(sab.resume_slot("nzo_1"))
            self.assertTrue(sab.delete_queue_item("nzo_2", del_files=False))
            self.assertTrue(sab.delete_queue_item("nzo_3", del_files=True))
            self.assertEqual(len(seen_qs), 4)
            for q in seen_qs:
                self.assertEqual(q.get("output"), ["json"])
            self.assertEqual(seen_qs[0].get("mode"), ["resume"])
            self.assertEqual(seen_qs[1].get("name"), ["resume"])
            self.assertEqual(seen_qs[1].get("value"), ["nzo_1"])
            self.assertEqual(seen_qs[2].get("name"), ["delete"])
            self.assertEqual(seen_qs[2].get("value"), ["nzo_2"])
            self.assertEqual(seen_qs[2].get("del_files"), ["0"])
            self.assertEqual(seen_qs[3].get("value"), ["nzo_3"])
            self.assertEqual(seen_qs[3].get("del_files"), ["1"])
        finally:
            srv.close()

    def test_sab_tuning_fail_closed_on_none_and_status_false(self) -> None:
        # Maps to Ref test_overhaul.py::test_sab_tuning_fail_closed_on_none_and_status_false
        state = {"misc_mode": "fail", "set_mode": "false", "set_calls": 0}

        def _handle(_method: str, path: str):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
            mode = (q.get("mode") or [""])[0]
            if mode == "get_config":
                if state["misc_mode"] == "fail":
                    return 200, {"status": False}
                return 200, {
                    "config": {
                        "misc": {
                            "par2_threads": 0,
                            "pause_on_post_processing": 1,
                            "direct_unpack": 0,
                            "direct_unpack_threads": 1,
                            "cache_limit": "128M",
                        }
                    }
                }
            if mode == "set_config":
                state["set_calls"] += 1
                kw = (q.get("keyword") or [""])[0]
                val = (q.get("value") or [""])[0]
                if state["set_mode"] == "false":
                    return 200, {"status": False}
                if state["set_mode"] == "sab5":
                    return 200, {"config": {"misc": {kw: val}}}
                return 200, {"status": True}
            if mode == "queue":
                return 200, {"queue": {"slots": []}}
            return 404, {}

        srv = _LoopbackServer(_handle)
        try:
            sab = DownloaderClient(srv.url, "synth-sab")
            # get_misc_config() returns None when config.misc is absent (never {}).
            self.assertIsNone(sab.get_misc_config())

            r_none = run_sab_tuning_apply_task(sab=sab, misc_cfg=None, backup_store={}, apply_actions=True)
            self.assertFalse(r_none["ok"])
            self.assertTrue(r_none["blocked"])
            self.assertEqual(state["set_calls"], 0)

            # set_config returning {"status": false} yields ok=False and does NOT set _sab_tuning_done=True.
            state["misc_mode"] = "ok"
            state["set_mode"] = "false"
            with tempfile.TemporaryDirectory() as td:
                d = Path(td)
                (d / ".mount_ok").write_text("ok\n", encoding="utf-8")
                s = SyncSettings(
                    data_dir=str(d),
                    media_dir=str(d),
                    require_separate_device=False,
                    state_file=str(d / "state.json"),
                    heartbeat_file=str(d / "hb"),
                    sabnzbd_url=srv.url,
                    sabnzbd_key="synth-sab",
                    dry_run=False,
                    enable_sab_tuning_apply=True,
                )
                rt = media_sync.MediaSyncRuntime(s, apply=True)
                out_fail = rt.run_cycle(force_all=True, now_epoch=1000.0)
                st_fail = out_fail["tasks"]["sab_tuning_apply"]
                self.assertFalse(st_fail["ok"])
                self.assertTrue(any(e.startswith("set_misc_failed:") for e in st_fail["errors"]))
                self.assertFalse(rt._sab_tuning_done)

                # Retry succeeds with SABnzbd 5.x response shape -> ok=True & _sab_tuning_done=True.
                state["set_mode"] = "sab5"
                out_ok = rt.run_cycle(force_all=True, now_epoch=1010.0)
                st_ok = out_ok["tasks"]["sab_tuning_apply"]
                self.assertTrue(st_ok["ok"])
                self.assertEqual(st_ok["errors"], [])
                self.assertTrue(rt._sab_tuning_done)
        finally:
            srv.close()

    def test_unfound_movies_fail_closed_and_jellyfin_specials(self) -> None:
        # Maps to Ref test_overhaul.py::test_unfound_movies_fail_closed_and_jellyfin_specials
        movies = [
            {"id": 1, "title": "Missing Film", "monitored": True, "hasFile": False, "isAvailable": True, "status": "released", "added": "2026-12-01T00:00:00Z"},
        ]
        now = 1798400000.0  # well past grace
        alerted: set[str] = set()
        r_blk = run_unfound_movies_task(
            movies=movies, alerted_ids=alerted, grace_sec=3600, now=now,
            queued_movie_ids=None, require_queue=True,
        )
        self.assertTrue(r_blk["blocked"])
        self.assertEqual(r_blk["alerts"], [])
        self.assertEqual(alerted, set())

        r_ok = run_unfound_movies_task(
            movies=movies, alerted_ids=alerted, grace_sec=3600, now=now,
            queued_movie_ids=set(), require_queue=True,
        )
        self.assertFalse(r_ok["blocked"])
        self.assertEqual([a["id"] for a in r_ok["alerts"]], [1])

        def _handle(_method: str, path: str):
            if "/Items" in path and "ParentId=jf1" in path:
                return 200, {
                    "Items": [
                        {
                            "ParentIndexNumber": 0,
                            "IndexNumber": 0,
                            "RunTimeTicks": 20_000_000,
                            "MediaSources": [{"Size": 20 * 1024**2, "MediaStreams": [{"Type": "Video", "Codec": "h264", "Width": 1920, "Height": 1080}]}],
                        },
                        {
                            "ParentIndexNumber": 0,
                            "IndexNumber": 1,
                            "RunTimeTicks": 20_000_000,
                            "MediaSources": [{"Size": 20 * 1024**2, "MediaStreams": [{"Type": "Video", "Codec": "h264", "Width": 1920, "Height": 1080}]}],
                        },
                        {
                            "ParentIndexNumber": False,
                            "IndexNumber": 9,
                            "RunTimeTicks": 20_000_000,
                            "MediaSources": [{"Size": 20 * 1024**2, "MediaStreams": [{"Type": "Video", "Codec": "h264", "Width": 1920, "Height": 1080}]}],
                        },
                        {
                            "ParentIndexNumber": 0,
                            "IndexNumber": True,
                            "RunTimeTicks": 20_000_000,
                            "MediaSources": [{"Size": 20 * 1024**2, "MediaStreams": [{"Type": "Video", "Codec": "h264", "Width": 1920, "Height": 1080}]}],
                        },
                        {
                            "ParentIndexNumber": 1,
                            "IndexNumber": 2,
                            "RunTimeTicks": 20_000_000,
                            "MediaSources": [{"Size": 20 * 1024**2, "MediaStreams": [{"Type": "Video", "Codec": "h264", "Width": 1920, "Height": 1080}]}],
                        },
                    ]
                }
            return 404, {}

        srv = _LoopbackServer(_handle)
        try:
            jf = JellyfinApiClient(srv.url, "synth-jf")
            inspector = JellyfinPipelineInspector(jf, ArrApiClient("", "", service="sonarr"))
            inspector.find_series_id = lambda *_a, **_kw: "jf1"  # type: ignore[method-assign]
            self.assertEqual(inspector.verified_episodes("Show", 0), ["E00", "E01"])
        finally:
            srv.close()

    def test_deletion_sync_fail_closed_and_fresh_queue_revalidation(self) -> None:
        # Maps to Ref test_overhaul.py::test_deletion_sync_fail_closed_and_fresh_queue_revalidation
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / ".mount_ok").write_text("ok\n", encoding="utf-8")
            missing_movie = str(d / "MissingFilm")
            s = SyncSettings(
                data_dir=str(d),
                media_dir=str(d),
                require_separate_device=False,
                state_file=str(d / "state.json"),
                heartbeat_file=str(d / "hb"),
                sabnzbd_url="http://127.0.0.1:8080",
                sabnzbd_key="sk",
                radarr_url="http://127.0.0.1:7878",
                radarr_key="rk",
                sonarr_url="http://127.0.0.1:8989",
                sonarr_key="nok",
                dry_run=False,
                enable_deletion_sync=True,
                retention_delete_enabled=True,
            )

            # 1) sab.queue() == None blocks deletion_sync before calling radarr.library().
            rt_blk = media_sync.MediaSyncRuntime(s, apply=True)
            rt_blk.sab = mock.Mock(configured=True)
            rt_blk.sab.queue.return_value = None
            rt_blk.sab.get_misc_config.return_value = {}
            rt_blk.radarr = mock.Mock(configured=True, base_url="http://127.0.0.1:7878")
            rt_blk.radarr.queue.return_value = []
            rt_blk.sonarr = mock.Mock(configured=True, base_url="http://127.0.0.1:8989")
            rt_blk.sonarr.queue.return_value = []
            out_blk = rt_blk.run_cycle(force_all=True, now_epoch=1000.0)
            self.assertTrue(out_blk["tasks"]["deletion_sync"]["blocked"])
            self.assertEqual(out_blk["tasks"]["deletion_sync"]["reason"], "active download terms unavailable (fail-closed)")
            rt_blk.radarr.delete_item.assert_not_called()
            # Direct task call also confirms radarr.library() is never invoked when active_terms is None.
            rad_unused = mock.Mock(configured=True, base_url="http://127.0.0.1:7878")
            r_dir_blk = run_deletion_sync_task(
                radarr=rad_unused, sonarr=mock.Mock(configured=False), protected_tags=frozenset(),
                mount_ok=True, retention_delete_enabled=True, apply_actions=True,
                active_terms=None, require_active_terms=True,
            )
            self.assertTrue(r_dir_blk["blocked"])
            rad_unused.library.assert_not_called()

            # 2) Initial scan protects obfuscated queued movieId=42; Sonarr seriesId=42 is isolated.
            rad = mock.Mock(configured=True, base_url="http://127.0.0.1:7878")
            rad.library.return_value = [{"id": 42, "title": "Test Movie", "tmdbId": 99, "path": missing_movie, "hasFile": True, "tags": []}]
            rad.tags.return_value = {}
            rad.delete_item.return_value = True
            son = mock.Mock(configured=True, base_url="http://127.0.0.1:8989")
            son.library.return_value = [{"id": 42, "title": "Other Series", "tvdbId": 88, "path": str(d / "OtherSeries"), "statistics": {"episodeFileCount": 1}, "tags": []}]
            son.tags.return_value = {}
            son.delete_item.return_value = True

            r_init_q = run_deletion_sync_task(
                radarr=rad, sonarr=son, protected_tags=frozenset(), mount_ok=True,
                retention_delete_enabled=True, apply_actions=False,
                media_dir=str(d), active_terms=set(), active_queue_keys={"arr_queue:radarr:42"},
            )
            self.assertEqual([p["service"] for p in r_init_q["proposals"]], ["sonarr"])

            # 3) Stale empty queue -> fresh MediaSyncRuntime _predelete_verify returns obfuscated movieId=42 -> NO delete!
            prev_plan = run_deletion_sync_task(
                radarr=rad, sonarr=mock.Mock(configured=False), protected_tags=frozenset(), mount_ok=True,
                retention_delete_enabled=True, apply_actions=False, media_dir=str(d),
            )
            s_fresh = SyncSettings(
                data_dir=str(d), media_dir=str(d), require_separate_device=False,
                state_file=str(d / "state2.json"), heartbeat_file=str(d / "hb2"),
                sabnzbd_url="http://127.0.0.1:8080", sabnzbd_key="sk",
                radarr_url="http://127.0.0.1:7878", radarr_key="rk",
                dry_run=False, enable_deletion_sync=True, retention_delete_enabled=True,
                deletion_confirm_hash=prev_plan["plan_sha256"],
            )
            rt_jit = media_sync.MediaSyncRuntime(s_fresh, apply=True)
            rt_jit._missing_tracker.min_cycles = 1
            rt_jit._missing_tracker.min_sec = 0.0
            rt_jit.sab = mock.Mock(configured=True)
            rt_jit.sab.queue.return_value = {"slots": []}
            rt_jit.sab.get_misc_config.return_value = {}
            rt_jit.radarr = mock.Mock(configured=True, base_url="http://127.0.0.1:7878")
            # Initial queue is empty; fresh JIT queue contains obfuscated release for movieId=42.
            rt_jit.radarr.queue.side_effect = [[], [{"movieId": 42, "title": "Obfuscated.Release.2026"}]]
            rt_jit.radarr.library.return_value = rad.library.return_value
            rt_jit.radarr.tags.return_value = {}
            rt_jit.radarr.delete_item.return_value = True
            out_jit = rt_jit.run_cycle(force_all=True, now_epoch=2000.0)
            ds_jit = out_jit["tasks"]["deletion_sync"]
            self.assertFalse(ds_jit["ok"])
            self.assertEqual(ds_jit["applied"], [])
            self.assertIn("item_protected_before_delete:radarr:42", ds_jit["errors"])
            rt_jit.radarr.delete_item.assert_not_called()

            # 4) Positive control: fresh queue empty -> deletes cleanly with deleteFiles=false&addImportListExclusion=false.
            r_ok = run_deletion_sync_task(
                radarr=rad, sonarr=mock.Mock(configured=False), protected_tags=frozenset(), mount_ok=True,
                retention_delete_enabled=True, apply_actions=True, media_dir=str(d),
                confirm_hash=prev_plan["plan_sha256"], require_confirm_hash=True,
                predelete_verify_fn=lambda: (True, set(), set(), set()),
            )
            self.assertTrue(r_ok["ok"])
            self.assertEqual([a["id"] for a in r_ok["applied"]], [42])
            rad.delete_item.assert_called_once_with("/api/v3/movie/42?deleteFiles=false&addImportListExclusion=false")

    def test_deletion_sync_null_title_skipped_without_crash(self) -> None:
        # Case A null-title safety check (multi-thread delete_lock & Case B intentionally not ported).
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            rad = mock.Mock(configured=True, base_url="http://127.0.0.1:7878")
            rad.library.return_value = [
                {"id": 77, "title": None, "path": str(d / "NullFilm"), "hasFile": True, "tags": []},
                {"id": 78, "title": "Valid Film", "path": str(d / "ValidFilm"), "hasFile": True, "tags": []},
            ]
            rad.tags.return_value = {}
            res = run_deletion_sync_task(
                radarr=rad, sonarr=mock.Mock(configured=False), protected_tags=frozenset(),
                mount_ok=True, retention_delete_enabled=True, apply_actions=False, media_dir=str(d),
            )
            self.assertTrue(res["ok"])
            self.assertEqual([p["id"] for p in res["proposals"]], [78])
            self.assertGreaterEqual(res["skipped_protected"], 1)

    def test_reconcile_startup_restores_stuck_abs_limit_and_preserves_active_stream(self) -> None:
        # Part 1 of Ref test_overhaul.py::test_reconcile_startup_restores_stuck_abs_limit_and_idle_skips_sessions.
        # Note: Part 2 (skipping Jellyfin /Sessions when SAB is idle) is intentionally NOT ported because
        # jf_sessions also feeds active_work and retention/deletion active-stream protection.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / ".mount_ok").write_text("ok\n", encoding="utf-8")
            s = SyncSettings(
                data_dir=str(d), media_dir=str(d), require_separate_device=False,
                state_file=str(d / "st.json"), heartbeat_file=str(d / "hb"),
                jellyfin_url="http://127.0.0.1:8096", jellyfin_key="jk",
                sabnzbd_url="http://127.0.0.1:8080", sabnzbd_key="sk",
                dry_run=False, sab_throttle_enabled=True,
            )

            # Failed restore keeps _throttle_reconciled=False so next cycle retries cleanly.
            rt = media_sync.MediaSyncRuntime(s, apply=True)
            rt.jellyfin = mock.Mock(configured=True)
            rt.jellyfin.sessions.return_value = []
            rt.sab = mock.Mock(configured=True, is_throttled=DownloaderClient.is_throttled)
            rt.sab.queue.return_value = {"speedlimit": "100", "speedlimit_abs": "26214400", "slots": []}
            rt.sab.get_misc_config.return_value = {}
            rt.sab.set_speedlimit.return_value = False
            r_retry = rt.run_cycle(now_epoch=1000.0)
            self.assertEqual(r_retry["throttle"]["reason"], "startup_reconcile_idle")
            self.assertFalse(rt._throttle_reconciled)
            rt.sab.set_speedlimit.assert_called_once_with("0")

            rt.sab.set_speedlimit.return_value = True
            rt.run_cycle(now_epoch=1010.0)
            self.assertTrue(rt._throttle_reconciled)
            self.assertEqual(rt._throttle_tier, TIER_UNLIMITED)
            self.assertEqual(rt.sab.set_speedlimit.call_count, 2)

            # Remote active stream on startup preserves moderate throttle without clearing speedlimit.
            rt_act = media_sync.MediaSyncRuntime(s, apply=True)
            rt_act.jellyfin = mock.Mock(configured=True)
            rt_act.jellyfin.sessions.return_value = [{"RemoteEndPoint": "100.64.0.9", "NowPlayingItem": {"Id": "1"}}]
            rt_act.sab = mock.Mock(configured=True, is_throttled=DownloaderClient.is_throttled)
            rt_act.sab.queue.return_value = {"speedlimit": "100", "speedlimit_abs": "26214400", "slots": []}
            rt_act.sab.get_misc_config.return_value = {}
            r_act = rt_act.run_cycle(now_epoch=1020.0)
            self.assertEqual(r_act["throttle"]["reason"], "startup_reconcile_remote")
            self.assertEqual(rt_act._throttle_tier, TIER_MODERATE)
            rt_act.sab.set_speedlimit.assert_not_called()

            # Video transcode on startup preserves heavy throttle without crashing or clearing speedlimit.
            rt_tc = media_sync.MediaSyncRuntime(s, apply=True)
            rt_tc.jellyfin = mock.Mock(configured=True)
            rt_tc.jellyfin.sessions.return_value = [
                {
                    "RemoteEndPoint": "100.64.0.9",
                    "NowPlayingItem": {"Id": "1"},
                    "TranscodingInfo": {"IsVideoDirect": False},
                }
            ]
            rt_tc.sab = mock.Mock(configured=True, is_throttled=DownloaderClient.is_throttled)
            rt_tc.sab.queue.return_value = {"speedlimit": "100", "speedlimit_abs": "26214400", "slots": []}
            rt_tc.sab.get_misc_config.return_value = {}
            r_tc = rt_tc.run_cycle(now_epoch=1030.0)
            self.assertEqual(r_tc["throttle"]["reason"], "startup_reconcile_transcode")
            self.assertEqual(rt_tc._throttle_tier, TIER_HEAVY)
            rt_tc.sab.set_speedlimit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
