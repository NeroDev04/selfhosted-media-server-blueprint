"""Regression tests for P1-B: monotonic cadences, discovery cache, backlog state, alert retry, and HTTP 500 log redaction."""

from __future__ import annotations

import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import media_sync  # noqa: E402
from toolkit import sync_tasks  # noqa: E402
from toolkit.http_client import HttpClient, ServiceHealth  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_media_ops import RetryCircuitBreaker  # noqa: E402
from toolkit.sync_pipeline_cards import _search_resume_ts  # noqa: E402
from toolkit.sync_tasks import (  # noqa: E402
    run_backlog_search_task,
    run_request_healing_task,
    run_unfound_movies_task,
)

UTC = datetime.timezone.utc
SYNTH_HTTP500_SECRET = "SYNTH_HTTP500_SECRET_9911"


def _start_server(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class _StubSonarr:
    def __init__(self, episodes_by_series: dict[int, list[dict] | None], episode_by_id: dict[int, dict] | None = None) -> None:
        self.configured = True
        self.episodes_by_series = episodes_by_series
        self.episode_by_id = episode_by_id or {}
        self.episode_calls = 0
        self.commands: list[dict] = []
        self.post_ok = True

    def queue(self, **_kw):
        return []

    def library(self, _ep, **_kw):
        return []

    def tags(self, **_kw):
        return {}

    def quality_profiles(self):
        return [{"id": 3, "name": "HD Balanced"}]

    def episodes(self, series_id: int):
        self.episode_calls += 1
        return self.episodes_by_series.get(series_id)

    def episode(self, ep_id: int):
        return self.episode_by_id.get(ep_id)

    def post_command(self, cmd: dict) -> bool:
        self.commands.append(dict(cmd))
        return self.post_ok


class _StubRadarr:
    def __init__(self, movies: list[dict] | None = None) -> None:
        self.configured = True
        self.movies = movies if movies is not None else []
        self.commands: list[dict] = []
        self.post_ok = True

    def queue(self, **_kw):
        return []

    def library(self, _ep, **_kw):
        return self.movies

    def tags(self, **_kw):
        return {}

    def quality_profiles(self):
        return [{"id": 4, "name": "1080p Standard"}]

    def post_command(self, cmd: dict) -> bool:
        self.commands.append(dict(cmd))
        return self.post_ok


class TestP1BCadenceAndDiscovery(unittest.TestCase):
    def test_cadence_uses_monotonic_seconds(self) -> None:
        cadence = media_sync._Cadence(30.0, now=100.0)
        self.assertFalse(cadence.due(115.0))
        self.assertFalse(cadence.due(129.9))
        self.assertTrue(cadence.due(130.0))
        self.assertFalse(cadence.due(145.0))
        self.assertTrue(cadence.due(165.0))

        startup_gate = media_sync._Cadence(180.0)
        self.assertTrue(startup_gate.due(10.0))
        self.assertFalse(startup_gate.due(25.0))

    def test_runtime_cadence_gates_two_cycles_in_30s_and_discovery_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".mount_ok").write_text("ok\n", encoding="utf-8")
            dl_dir = root / "downloads"
            dl_dir.mkdir()
            show_dir = root / "SeriesA"
            show_dir.mkdir()
            s = SyncSettings(
                data_dir=str(root),
                media_dir=str(root),
                downloads_dir=str(dl_dir),
                require_separate_device=False,
                state_file=str(root / "state.json"),
                heartbeat_file=str(root / "hb"),
                dry_run=False,
                radarr_url="http://127.0.0.1:7878",
                radarr_key="rk",
                sonarr_url="http://127.0.0.1:8989",
                sonarr_key="sk",
                sabnzbd_url="http://127.0.0.1:8080",
                sabnzbd_key="sbk",
                seerr_url="http://127.0.0.1:5055",
                seerr_key="sek",
                enable_auto_import=True,
                enable_force_import=True,
                enable_request_healing=True,
                enable_backlog_search=True,
                enable_unfound_movies=True,
                enable_usenet_cleanup=True,
                enable_orphan_import=True,
                enable_sab_tuning_apply=True,
                enable_favorite_sync=True,
                enable_maintainerr_guard=True,
                enable_deletion_sync=True,
                enable_access_sync=True,
                enable_collection_sync=True,
            )
            rt = media_sync.MediaSyncRuntime(s, apply=True)
            sonarr = _StubSonarr(
                {1: [{"id": 10, "seasonNumber": 1, "episodeNumber": 1, "monitored": True, "hasFile": False, "airDateUtc": "2026-01-01T00:00:00Z"}]}
            )
            sonarr.library = lambda _ep, **_kw: [{"id": 1, "title": "SeriesA", "monitored": True, "path": str(show_dir)}]  # type: ignore[method-assign]
            radarr = _StubRadarr([])
            rt.sonarr = sonarr  # type: ignore[assignment]
            rt.radarr = radarr  # type: ignore[assignment]
            rt.sab = mock.Mock(configured=True)
            rt.sab.queue.return_value = {"slots": []}
            rt.sab.history.return_value = []
            rt.sab.get_misc_config.return_value = {"pause_on_post_processing": "1"}
            rt.seerr = mock.Mock(configured=True)
            rt.seerr.requests.return_value = []
            rt.seerr.all_requests_cached.return_value = []
            rt.seerr.failed_requests.return_value = []

            disk_walks = [0]
            orig_walk = sync_tasks._series_folder_files

            def _counting_walk(path):
                disk_walks[0] += 1
                return orig_walk(path)

            mono_now = [100.0]
            with (
                mock.patch.object(sync_tasks, "_series_folder_files", side_effect=_counting_walk),
                mock.patch.object(media_sync.time, "monotonic", side_effect=lambda: mono_now[0]),
                mock.patch.object(sync_tasks.time, "monotonic", side_effect=lambda: mono_now[0]),
            ):
                # Cycle 1 (startup): all tasks execute; Episode API & disk walk run ONCE
                r1 = rt.run_cycle(now_epoch=1_800_000_000.0)
                self.assertIn("backlog_search_sonarr", r1["tasks"])
                self.assertIn("unfound_movies", r1["tasks"])
                self.assertIn("usenet_cleanup", r1["tasks"])
                self.assertIn("sab_tuning_apply", r1["tasks"])
                self.assertEqual(sonarr.episode_calls, 1)
                self.assertEqual(disk_walks[0], 1)

                # Cycle 2 at +5s: even 15s queue_cadence waits
                mono_now[0] = 105.0
                r2 = rt.run_cycle(now_epoch=1_800_000_005.0)
                self.assertNotIn("auto_import_radarr", r2["tasks"])
                self.assertNotIn("force_import_radarr", r2["tasks"])
                self.assertNotIn("request_healing", r2["tasks"])
                self.assertNotIn("backlog_search_sonarr", r2["tasks"])
                self.assertEqual(sonarr.episode_calls, 1)
                self.assertEqual(disk_walks[0], 1)

                # Cycle 3 at +20s (2 cycles within 30s): 15s queue tasks run; 180s/120s/300s/600s/startup skipped!
                mono_now[0] = 120.0
                r3 = rt.run_cycle(now_epoch=1_800_000_020.0)
                self.assertIn("auto_import_radarr", r3["tasks"])
                self.assertIn("force_import_radarr", r3["tasks"])
                self.assertIn("request_healing", r3["tasks"])
                for skipped in (
                    "backlog_search_sonarr", "unfound_movies", "usenet_cleanup",
                    "orphan_import_radarr", "deletion_sync", "favorite_sync",
                    "maintainerr_guard", "access_sync", "collection_sync", "sab_tuning_apply",
                ):
                    self.assertNotIn(skipped, r3["tasks"])
                self.assertEqual(sonarr.episode_calls, 1)
                self.assertEqual(disk_walks[0], 1)

                # force_all=True inside 5m discovery cache still avoids redundant Episode API & disk walks
                rt.run_cycle(force_all=True, now_epoch=1_800_000_025.0)
                self.assertEqual(sonarr.episode_calls, 1)
                self.assertEqual(disk_walks[0], 1)

                # At +190s: 180s backlog_cadence fires, 300s discovery_cache STILL avoids refetch!
                mono_now[0] = 290.0
                r4 = rt.run_cycle(now_epoch=1_800_000_190.0)
                self.assertIn("backlog_search_sonarr", r4["tasks"])
                self.assertIn("unfound_movies", r4["tasks"])
                self.assertNotIn("usenet_cleanup", r4["tasks"])
                self.assertEqual(sonarr.episode_calls, 1)
                self.assertEqual(disk_walks[0], 1)

                # At +370s (290+180): 180s backlog_cadence fires AND 300s discovery_cache expired -> refreshes!
                mono_now[0] = 470.0
                rt.run_cycle(now_epoch=1_800_000_370.0)
                self.assertEqual(sonarr.episode_calls, 2)
                self.assertEqual(disk_walks[0], 2)

    def test_backlog_discovery_deadline_and_partial_errors_do_not_prune_retry_state(self) -> None:
        breaker = RetryCircuitBreaker()
        breaker.record_failure("backlog:sonarr:ep:999", now=100.0)
        cli = _StubSonarr({1: [], 2: []})
        cache: dict = {"timestamp": None, "retry_after_mono": 0.0, "series_episodes": {}, "series_files": {}}
        t0 = 100.0
        with mock.patch.object(sync_tasks.time, "monotonic", side_effect=[t0 + 1.0, t0 + 46.0]):
            r_dl = run_backlog_search_task(
                app_name="sonarr",
                client=cli,
                items=[{"id": 1, "monitored": True}, {"id": 2, "monitored": True}],
                breaker=breaker,
                now=1_800_000_000.0,
                apply_actions=False,
                episode_level=True,
                discovery_time_budget_sec=45.0,
                discovery_cache=cache,
                now_mono=t0,
            )
        self.assertTrue(r_dl["discovery_incomplete"])
        self.assertIn("backlog:sonarr:ep:999", breaker.export())

        # Single transient episodes()=None (below fast_fail=3) MUST NOT prune retry_state!
        partial_cli = _StubSonarr({1: None, 2: []})
        cache2: dict = {"timestamp": None, "retry_after_mono": 0.0, "series_episodes": {}, "series_files": {}}
        with mock.patch.object(sync_tasks.time, "monotonic", return_value=200.0):
            r_part = run_backlog_search_task(
                app_name="sonarr",
                client=partial_cli,
                items=[{"id": 1, "monitored": True}, {"id": 2, "monitored": True}],
                breaker=breaker,
                now=1_800_000_100.0,
                apply_actions=False,
                episode_level=True,
                discovery_fast_fail_errors=3,
                discovery_cache=cache2,
                now_mono=200.0,
            )
        self.assertTrue(r_part["discovery_incomplete"])
        self.assertIn("backlog:sonarr:ep:999", breaker.export())

        # Fast-fail (3 consecutive None) enters 60s backoff & keeps retry_state
        ff_cli = _StubSonarr({1: None, 2: None, 3: None})
        cache3: dict = {"timestamp": None, "retry_after_mono": 0.0, "series_episodes": {}, "series_files": {}}
        with mock.patch.object(sync_tasks.time, "monotonic", return_value=300.0):
            r_ff1 = run_backlog_search_task(
                app_name="sonarr",
                client=ff_cli,
                items=[{"id": i, "monitored": True} for i in (1, 2, 3)],
                breaker=breaker,
                now=1_800_000_200.0,
                apply_actions=False,
                episode_level=True,
                discovery_fast_fail_errors=3,
                discovery_cache=cache3,
                now_mono=300.0,
            )
        self.assertTrue(r_ff1["discovery_incomplete"])
        self.assertFalse(r_ff1["ok"])
        self.assertEqual(ff_cli.episode_calls, 3)
        self.assertIn("backlog:sonarr:ep:999", breaker.export())
        # Within 60s retry backoff: zero extra API calls
        with mock.patch.object(sync_tasks.time, "monotonic", return_value=320.0):
            run_backlog_search_task(
                app_name="sonarr",
                client=ff_cli,
                items=[{"id": i, "monitored": True} for i in (1, 2, 3)],
                breaker=breaker,
                now=1_800_000_220.0,
                apply_actions=False,
                episode_level=True,
                discovery_fast_fail_errors=3,
                discovery_cache=cache3,
                now_mono=320.0,
            )
        self.assertEqual(ff_cli.episode_calls, 3)

    def test_discovery_clock_small_now_mono_and_real_deadline_budget(self) -> None:
        breaker = RetryCircuitBreaker()
        breaker.record_failure("backlog:sonarr:ep:999", now=100.0)

        # (a) Small injected now_mono=100.0 under real uptime (>145s) MUST NOT abort prematurely,
        #     and a deleted/missing series folder (None result) is cached without double disk walks.
        disk_walks = [0]
        orig_walk = sync_tasks._series_folder_files

        def _counting_walk(path):
            disk_walks[0] += 1
            return orig_walk(path)

        with tempfile.TemporaryDirectory() as td:
            missing_dir = Path(td) / "deleted-show"
            cli = _StubSonarr({1: []})
            cache: dict = {"timestamp": None, "retry_after_mono": 0.0, "series_episodes": {}, "series_files": {}}
            items = [{"id": 1, "title": "Deleted", "monitored": True, "path": str(missing_dir)}]
            with mock.patch.object(sync_tasks, "_series_folder_files", side_effect=_counting_walk):
                r1 = run_backlog_search_task(
                    app_name="sonarr", client=cli, items=items, breaker=breaker,
                    now=1_800_000_000.0, apply_actions=False, episode_level=True,
                    discovery_cache=cache, now_mono=100.0,
                )
                r2 = run_backlog_search_task(
                    app_name="sonarr", client=cli, items=items, breaker=breaker,
                    now=1_800_000_020.0, apply_actions=False, episode_level=True,
                    discovery_cache=cache, now_mono=120.0,
                )
            self.assertFalse(r1["discovery_incomplete"])
            self.assertEqual(cli.episode_calls, 1)
            self.assertEqual(disk_walks[0], 1)
            self.assertIn(1, cache["series_files"])
            self.assertIsNone(cache["series_files"][1])
            self.assertEqual(r2["proposals"], [])

        # (b) Consistent injectable mono_fn enforces deadline budget without touching real clock.
        breaker.record_failure("backlog:sonarr:ep:999", now=100.0)
        fake_now = [100.0]

        class _SlowInjectedCli(_StubSonarr):
            def episodes(self, series_id: int):
                self.episode_calls += 1
                fake_now[0] += 3.0
                return []

        cli_inj = _SlowInjectedCli({1: [], 2: []})
        cache_inj: dict = {"timestamp": None, "retry_after_mono": 0.0, "series_episodes": {}, "series_files": {}}
        r_inj = run_backlog_search_task(
            app_name="sonarr", client=cli_inj,
            items=[{"id": 1, "monitored": True}, {"id": 2, "monitored": True}],
            breaker=breaker, now=1_800_000_000.0, apply_actions=False, episode_level=True,
            discovery_time_budget_sec=2.0, discovery_cache=cache_inj, mono_fn=lambda: fake_now[0],
        )
        self.assertTrue(r_inj["discovery_incomplete"])
        self.assertEqual(cli_inj.episode_calls, 1)
        self.assertIn("backlog:sonarr:ep:999", breaker.export())

        # (c) Real time.monotonic() deadline still fires on a genuinely slow HTTP call even with small now_mono=100.0.
        class _RealSlowCli(_StubSonarr):
            def episodes(self, series_id: int):
                self.episode_calls += 1
                time.sleep(1.05)
                return []

        cli_real = _RealSlowCli({1: [], 2: []})
        cache_real: dict = {"timestamp": None, "retry_after_mono": 0.0, "series_episodes": {}, "series_files": {}}
        r_real = run_backlog_search_task(
            app_name="sonarr", client=cli_real,
            items=[{"id": 1, "monitored": True}, {"id": 2, "monitored": True}],
            breaker=breaker, now=1_800_000_000.0, apply_actions=False, episode_level=True,
            discovery_time_budget_sec=1.0, discovery_cache=cache_real, now_mono=100.0,
        )
        self.assertTrue(r_real["discovery_incomplete"])
        self.assertEqual(cli_real.episode_calls, 1)
        self.assertIn("backlog:sonarr:ep:999", breaker.export())


class TestP1BBacklogStateAndRetries(unittest.TestCase):
    def test_backlog_search_respects_grace_and_queue_srt_and_s01e030(self) -> None:
        now_dt = datetime.datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
        now = now_dt.timestamp()
        with tempfile.TemporaryDirectory() as td:
            show_dir = Path(td) / "Example Show"
            season_dir = show_dir / "Season 01"
            season_dir.mkdir(parents=True)
            series = [{"id": 1, "title": "Example Show", "monitored": True, "path": str(show_dir)}]
            eps = [
                {"id": 13, "seasonNumber": 1, "episodeNumber": 3, "monitored": True, "hasFile": False, "airDateUtc": "2026-06-01T00:00:00Z"},
                {"id": 21, "seasonNumber": 2, "episodeNumber": 1, "monitored": True, "hasFile": False, "airDateUtc": "2026-06-01T00:00:00Z"},
                {"id": 22, "seasonNumber": 2, "episodeNumber": 2, "monitored": True, "hasFile": False, "airDateUtc": "2026-12-01T00:00:00Z"},
            ]
            cli = _StubSonarr({1: eps})
            breaker = RetryCircuitBreaker(max_retries=3, cooldown_sec=600.0, lockout_sec=21600.0, long_lockout_sec=86400.0)
            cache: dict = {"timestamp": None, "retry_after_mono": 0.0, "series_episodes": {}, "series_files": {}}

            # Episode 13 queued -> absent from breaker state
            run_backlog_search_task(
                app_name="sonarr", client=cli, items=series, breaker=breaker, now=now, apply_actions=True,
                episode_level=True, queued_episode_ids={13, 21}, now_utc_dt=now_dt, discovery_cache=cache,
            )
            self.assertNotIn("backlog:sonarr:ep:13", breaker.export())
            self.assertEqual(cli.commands, [])

            # Remove 13 from queue -> records first_seen, 30m grace blocks immediate search
            cache["timestamp"] = 0.0
            run_backlog_search_task(
                app_name="sonarr", client=cli, items=series, breaker=breaker, now=now, apply_actions=True,
                episode_level=True, queued_episode_ids={21}, now_utc_dt=now_dt, discovery_cache=cache,
            )
            state = breaker.export()
            self.assertIn("backlog:sonarr:ep:13", state)
            self.assertNotIn("backlog:sonarr:ep:21", state)
            self.assertNotIn("backlog:sonarr:ep:22", state)
            self.assertEqual(cli.commands, [])

            # After 30m grace -> EpisodeSearch #1 sent
            run_backlog_search_task(
                app_name="sonarr", client=cli, items=series, breaker=breaker, now=now + 1801.0, apply_actions=True,
                episode_level=True, queued_episode_ids={21}, now_utc_dt=now_dt, discovery_cache=cache,
            )
            self.assertEqual(cli.commands, [{"name": "EpisodeSearch", "episodeIds": [13]}])
            self.assertEqual(breaker.export()["backlog:sonarr:ep:13"]["retries"], 1)

            # Non-video .srt and S01E030.mkv MUST NOT mask missing S01E03!
            cli.commands.clear()
            (season_dir / "Example.Show.S01E03.de.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nSub\n", encoding="utf-8")
            (season_dir / "Example.Show.S01E030.1080p.mkv").write_bytes(b"x" * 1024)
            cache["timestamp"] = 0.0
            run_backlog_search_task(
                app_name="sonarr", client=cli, items=series, breaker=breaker, now=now + 2500.0, apply_actions=True,
                episode_level=True, queued_episode_ids={21}, now_utc_dt=now_dt, discovery_cache=cache,
            )
            self.assertEqual(cli.commands, [{"name": "EpisodeSearch", "episodeIds": [13]}])
            self.assertEqual(breaker.export()["backlog:sonarr:ep:13"]["retries"], 2)

            # Real video file in Season 01 clears retry state and stops searches
            cli.commands.clear()
            (season_dir / "Example.Show.S01E03.1080p.mkv").write_bytes(b"x" * 1024)
            cache["timestamp"] = 0.0
            run_backlog_search_task(
                app_name="sonarr", client=cli, items=series, breaker=breaker, now=now + 3200.0, apply_actions=True,
                episode_level=True, queued_episode_ids={21}, now_utc_dt=now_dt, discovery_cache=cache,
            )
            self.assertNotIn("backlog:sonarr:ep:13", breaker.export())
            self.assertEqual(cli.commands, [])

        # Pipeline lookup key matches backlog:sonarr:ep:{id}
        rs = {"backlog:sonarr:ep:42": {"retries": 3, "last_attempt": 1000.0, "retry_notification": True}}
        self.assertEqual(_search_resume_ts(rs, 42), 1000.0 + 86400.0)

    def test_backlog_fresh_state_persisted_and_dry_run_traceless(self) -> None:
        now_dt = datetime.datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
        now = now_dt.timestamp()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".mount_ok").write_text("ok\n", encoding="utf-8")
            state_file = root / "state.json"

            # Dry-run with missing state file creates nothing
            s_dry = SyncSettings(
                data_dir=str(root), media_dir=str(root), require_separate_device=False,
                state_file=str(state_file), heartbeat_file=str(root / "hb"),
                sonarr_url="http://127.0.0.1:8989", sonarr_key="sk",
                radarr_url="http://127.0.0.1:7878", radarr_key="rk",
                dry_run=True, enable_backlog_search=True, enable_unfound_movies=True,
            )
            rt_dry = media_sync.MediaSyncRuntime(s_dry, apply=False)
            fresh_ep = {"id": 50, "seasonNumber": 1, "episodeNumber": 1, "monitored": True, "hasFile": False,
                        "airDateUtc": (now_dt - datetime.timedelta(hours=10)).isoformat().replace("+00:00", "Z")}
            rt_dry.sonarr = _StubSonarr({1: [fresh_ep]})  # type: ignore[assignment]
            rt_dry.sonarr.library = lambda _ep, **_kw: [{"id": 1, "title": "FreshShow", "monitored": True}]  # type: ignore[method-assign]
            rt_dry.radarr = _StubRadarr([{"id": 9, "title": "Unfound", "monitored": True, "hasFile": False, "added": "2026-06-01T00:00:00Z"}])  # type: ignore[assignment]
            rt_dry.run_cycle(force_all=True, now_epoch=now)
            self.assertFalse(state_file.exists())
            self.assertEqual(rt_dry._backlog_fresh_state, {})
            self.assertEqual(rt_dry._unfound_alerted, set())

            # Apply run persists _backlog_fresh_state with 0600 mode
            s_app = SyncSettings(
                data_dir=str(root), media_dir=str(root), require_separate_device=False,
                state_file=str(state_file), heartbeat_file=str(root / "hb"),
                sonarr_url="http://127.0.0.1:8989", sonarr_key="sk",
                dry_run=False, enable_backlog_search=True,
            )
            rt1 = media_sync.MediaSyncRuntime(s_app, apply=True)
            son1 = _StubSonarr({1: [fresh_ep]})
            son1.library = lambda _ep, **_kw: [{"id": 1, "title": "FreshShow", "monitored": True}]  # type: ignore[method-assign]
            rt1.sonarr = son1  # type: ignore[assignment]
            rt1.run_cycle(force_all=True, now_epoch=now)
            self.assertEqual(len(son1.commands), 1)
            self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["backlog_fresh_state"]["backlog:sonarr:ep:50"], now)

            # Existing state file hash/mtime untouched by dry-run
            before_sha = hashlib.sha256(state_file.read_bytes()).hexdigest()
            before_mtime = state_file.stat().st_mtime_ns
            rt_dry2 = media_sync.MediaSyncRuntime(s_dry, apply=False)
            rt_dry2.sonarr = _StubSonarr({1: [fresh_ep]})  # type: ignore[assignment]
            rt_dry2.sonarr.library = lambda _ep, **_kw: [{"id": 1, "title": "FreshShow", "monitored": True}]  # type: ignore[method-assign]
            rt_dry2.radarr = _StubRadarr([])  # type: ignore[assignment]
            rt_dry2.run_cycle(force_all=True, now_epoch=now + 60)
            self.assertEqual(hashlib.sha256(state_file.read_bytes()).hexdigest(), before_sha)
            self.assertEqual(state_file.stat().st_mtime_ns, before_mtime)

            # Restart loads _backlog_fresh_state and does NOT re-search within 4h window
            rt2 = media_sync.MediaSyncRuntime(s_app, apply=True)
            son2 = _StubSonarr({1: [fresh_ep]})
            son2.library = lambda _ep, **_kw: [{"id": 1, "title": "FreshShow", "monitored": True}]  # type: ignore[method-assign]
            rt2.sonarr = son2  # type: ignore[assignment]
            rt2.run_cycle(force_all=True, now_epoch=now + 3600.0)
            self.assertEqual(son2.commands, [])

    def test_missing_queue_fail_closed_failed_post_and_backlog_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".mount_ok").write_text("ok\n", encoding="utf-8")
            s = SyncSettings(
                data_dir=str(root), media_dir=str(root), require_separate_device=False,
                state_file=str(root / "st.json"), heartbeat_file=str(root / "hb"),
                sonarr_url="http://127.0.0.1:8989", sonarr_key="sk",
                radarr_url="http://127.0.0.1:7878", radarr_key="rk",
                sabnzbd_url="http://127.0.0.1:8080", sabnzbd_key="sbk",
                dry_run=False, enable_backlog_search=True, enable_unfound_movies=True,
                backlog_episode_grace_sec=0.0, backlog_search_cooldown_sec=3600.0,
            )
            rt = media_sync.MediaSyncRuntime(s, apply=True)
            rt.sonarr = mock.Mock(configured=True)
            rt.sonarr.queue.return_value = None
            rt.radarr = mock.Mock(configured=True)
            rt.radarr.queue.return_value = None
            rt.sab = mock.Mock(configured=True)
            rt.sab.queue.return_value = None
            rt.sab.get_misc_config.return_value = {}
            res = rt.run_cycle(force_all=True, now_epoch=1_800_000_000.0)
            self.assertTrue(res["tasks"]["backlog_search_sonarr"]["blocked"])
            self.assertTrue(res["tasks"]["backlog_search_radarr"]["blocked"])
            self.assertTrue(res["tasks"]["unfound_movies"]["blocked"])
            rt.sonarr.post_command.assert_not_called()
            rt.radarr.post_command.assert_not_called()

            # Sonarr queue ok, SAB queue unavailable -> still fail-closed!
            rt.sonarr.queue.return_value = []
            rt.radarr.queue.return_value = []
            rt.radarr.library.return_value = []
            res2 = rt.run_cycle(force_all=True, now_epoch=1_800_000_010.0)
            self.assertTrue(res2["tasks"]["backlog_search_sonarr"]["blocked"])
            self.assertEqual(res2["tasks"]["backlog_search_sonarr"]["reason"], "sabnzbd queue unavailable")

        # Failed post_command() does NOT consume retry budget (Sonarr + Radarr)
        br = RetryCircuitBreaker(max_retries=2, cooldown_sec=600.0, lockout_sec=21600.0, long_lockout_sec=86400.0)
        son_fail = _StubSonarr({1: [{"id": 7, "seasonNumber": 1, "episodeNumber": 1, "monitored": True, "hasFile": False, "airDateUtc": "2020-01-01T00:00:00Z"}]})
        son_fail.post_ok = False
        r_son = run_backlog_search_task(
            app_name="sonarr", client=son_fail, items=[{"id": 1, "title": "S", "monitored": True}],
            breaker=br, now=1_800_000_000.0, apply_actions=True, episode_level=True, episode_grace_period_sec=0.0,
        )
        self.assertFalse(r_son["ok"])
        self.assertEqual(br.export()["backlog:sonarr:ep:7"]["retries"], 0)
        self.assertEqual(br.export()["backlog:sonarr:ep:7"]["last_attempt"], 0.0)

        rad_fail = _StubRadarr([{"id": 8, "title": "M", "monitored": True, "hasFile": False, "isAvailable": True, "status": "released"}])
        rad_fail.post_ok = False
        r_rad = run_backlog_search_task(
            app_name="radarr", client=rad_fail, items=rad_fail.movies,
            breaker=br, now=1_800_000_000.0, apply_actions=True,
        )
        self.assertFalse(r_rad["ok"])
        self.assertNotIn("backlog:radarr:8", br.export())

        # backlog_search_cooldown_sec overrides short lockout window cleanly (3600s instead of 21600s)
        br.record_failure("backlog:radarr:8", now=1000.0)
        br.record_failure("backlog:radarr:8", now=1700.0)
        rad_ok = _StubRadarr([{"id": 8, "title": "M", "monitored": True, "hasFile": False, "isAvailable": True, "status": "released"}])
        r_wait = run_backlog_search_task(
            app_name="radarr", client=rad_ok, items=rad_ok.movies, breaker=br,
            now=3500.0, apply_actions=True, lockout_sec=3600.0, defer_alert_mark=True,
        )
        self.assertEqual(r_wait["applied"], [])
        r_go = run_backlog_search_task(
            app_name="radarr", client=rad_ok, items=rad_ok.movies, breaker=br,
            now=5301.0, apply_actions=True, lockout_sec=3600.0, defer_alert_mark=True,
        )
        self.assertEqual(len(r_go["applied"]), 1)

    def test_alert_flags_deferred_retry_without_spam_for_backlog_unfound_and_request_healing(self) -> None:
        hook_mode = ["fail"]
        received: list[dict] = []

        class _Hook(BaseHTTPRequestHandler):
            def do_POST(self):
                ln = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(ln)
                if hook_mode[0] == "fail":
                    self.send_response(500)
                    self.end_headers()
                    return
                received.append(json.loads(raw.decode("utf-8")))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_a):
                pass

        srv, url = _start_server(_Hook)
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                (root / ".mount_ok").write_text("ok\n", encoding="utf-8")
                s = SyncSettings(
                    data_dir=str(root), media_dir=str(root), require_separate_device=False,
                    state_file=str(root / "st.json"), heartbeat_file=str(root / "hb"),
                    sonarr_url="http://127.0.0.1:8989", sonarr_key="sk",
                    radarr_url="http://127.0.0.1:7878", radarr_key="rk",
                    seerr_url="http://127.0.0.1:5055", seerr_key="sek",
                    notify_webhook_url=f"{url}/api/webhooks/1/tok",
                    notify_format="generic",
                    dry_run=False,
                    enable_backlog_search=True,
                    enable_unfound_movies=True,
                    enable_request_healing=True,
                    retry_max_attempts=3,
                    retry_long_lockout_sec=86400.0,
                )
                rt = media_sync.MediaSyncRuntime(s, apply=True)
                now = 1_800_000_000.0
                last = int(now - 120)
                rt.breaker.load({
                    "backlog:sonarr:ep:13": {"first_seen": last - 6000, "retries": 3, "last_attempt": last, "lockout_alert_sent": False},
                    "seerr_retry:77": {"retries": 3, "last_attempt": last, "lockout_alert_sent": False},
                })
                son = _StubSonarr({1: [{"id": 13, "seasonNumber": 1, "episodeNumber": 3, "monitored": True, "hasFile": False, "airDateUtc": "2020-01-01T00:00:00Z"}]})
                son.library = lambda _ep, **_kw: [{"id": 1, "title": "Show", "monitored": True}]  # type: ignore[method-assign]
                rad = _StubRadarr([{"id": 5, "title": "Missing Film", "monitored": True, "hasFile": False, "added": "2020-01-01T00:00:00Z", "isAvailable": True, "status": "released"}])
                rt.sonarr = son  # type: ignore[assignment]
                rt.radarr = rad  # type: ignore[assignment]
                rt.seerr = mock.Mock(configured=True)
                rt.seerr.requests.return_value = []
                rt.seerr.all_requests_cached.return_value = []
                rt.seerr.failed_requests.return_value = [{"id": 77, "status": 4, "type": "movie", "createdAt": "2027-01-14T00:00:00Z"}]
                rt.seerr.requester_and_status.return_value = {}

                # Attempt 1: webhook fails -> alert flags stay False, retry_notification=True, unfound NOT marked
                rt.run_cycle(force_all=True, now_epoch=now)
                br_st = rt.breaker.export()
                self.assertFalse(br_st["backlog:sonarr:ep:13"]["lockout_alert_sent"])
                self.assertTrue(br_st["backlog:sonarr:ep:13"]["retry_notification"])
                self.assertFalse(br_st["seerr_retry:77"]["lockout_alert_sent"])
                self.assertTrue(br_st["seerr_retry:77"]["retry_notification"])
                self.assertNotIn("5", rt._unfound_alerted)
                self.assertEqual(son.commands, [])
                self.assertEqual(_search_resume_ts(br_st, 13), last + 86400.0)

                # Attempt 2 at +10s: anti-spam cooldown prevents immediate resend
                hook_mode[0] = "ok"
                rt.run_cycle(force_all=True, now_epoch=now + 10.0)
                self.assertEqual(received, [])

                # Attempt 3 at +65s: retries succeed, all 3 alerts delivered, flags set True
                rt.run_cycle(force_all=True, now_epoch=now + 65.0)
                self.assertEqual(len(received), 3)
                br_st2 = rt.breaker.export()
                self.assertTrue(br_st2["backlog:sonarr:ep:13"]["lockout_alert_sent"])
                self.assertFalse(br_st2["backlog:sonarr:ep:13"]["retry_notification"])
                self.assertTrue(br_st2["seerr_retry:77"]["lockout_alert_sent"])
                self.assertIn("5", rt._unfound_alerted)
                bl_msg = next(r for r in received if "Show" in r["title"])
                self.assertIn(f"<t:{last + 86400}:R>", "\n".join(bl_msg["lines"]))
                self.assertEqual(son.commands, [])

                # Attempt 4 at +200s: ZERO duplicate alerts!
                rt.run_cycle(force_all=True, now_epoch=now + 200.0)
                self.assertEqual(len(received), 3)
        finally:
            srv.shutdown()
            srv.server_close()


class TestP1BHttp500LogRedaction(unittest.TestCase):
    def test_api_client_logs_never_contain_api_key(self) -> None:
        class _Http500Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(500)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(f"error apikey={SYNTH_HTTP500_SECRET}".encode("utf-8"))

            def log_message(self, *_a):
                pass

        srv, url = _start_server(_Http500Handler)
        records: list[str] = []

        class _CaptureHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record.getMessage())

        log = logging.getLogger("media_sync")
        handler = _CaptureHandler()
        log.addHandler(handler)
        try:
            sh = ServiceHealth(("jellyfin",))
            hc = HttpClient(health=sh)
            st, payload, err = hc.request(
                "GET",
                f"{url}/Users?api_key={SYNTH_HTTP500_SECRET}",
                headers={"Authorization": f"Bearer {SYNTH_HTTP500_SECRET}"},
                service="jellyfin",
                max_retries=0,
            )
            self.assertEqual(st, 500)
            self.assertIsNone(payload)
            self.assertIsNotNone(err)
            self.assertIn("api_key=***", err or "")
            self.assertNotIn(SYNTH_HTTP500_SECRET, err or "")
            self.assertTrue(sh.is_healthy("jellyfin"))

            # Verify daemon logger redaction pipeline with real logging.Handler on HTTP 500 error text
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                (root / ".mount_ok").write_text("ok\n", encoding="utf-8")
                lock_f = root / "ms.lock"
                env = {
                    "DATA_ROOT": str(root),
                    "MEDIA_DIR": str(root),
                    "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "false",
                    "MEDIA_SYNC_STATE_FILE": str(root / "state.json"),
                    "MEDIA_SYNC_HEARTBEAT_FILE": str(root / "hb"),
                    "JELLYFIN_API_KEY": SYNTH_HTTP500_SECRET,
                    "POLL_INTERVAL_ACTIVE": "0.01",
                    "POLL_INTERVAL_IDLE": "0.01",
                }

                class _OneCycleEv:
                    def __init__(self) -> None:
                        self._done = False

                    def is_set(self) -> bool:
                        return self._done

                    def wait(self, _s: float) -> bool:
                        self._done = True
                        return True

                orig_run = media_sync.MediaSyncRuntime.run_cycle

                def _emit_500_run(self, *args, **kwargs):
                    out = orig_run(self, *args, **kwargs)
                    out["errors"].append(err or "")
                    out["errors"].append(f"HTTP 500 {url}/Users?api_key={SYNTH_HTTP500_SECRET} Bearer {SYNTH_HTTP500_SECRET}")
                    return out

                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch.object(media_sync.threading, "Event", _OneCycleEv),
                    mock.patch.object(media_sync.MediaSyncRuntime, "run_cycle", _emit_500_run),
                ):
                    rc = media_sync.main(["--lock-file", str(lock_f)])
                self.assertEqual(rc, 0)
        finally:
            log.removeHandler(handler)
            srv.shutdown()
            srv.server_close()

        joined = "\n".join(records)
        self.assertIn("api_key=***", joined)
        self.assertNotIn(SYNTH_HTTP500_SECRET, joined)

    def test_config_cadence_validation_and_defaults_safe(self) -> None:
        s_def = SyncSettings.from_env()
        self.assertTrue(s_def.dry_run)
        self.assertFalse(s_def.enable_backlog_search)
        self.assertFalse(s_def.enable_unfound_movies)
        self.assertFalse(s_def.enable_request_healing)
        self.assertFalse(s_def.enable_usenet_cleanup)
        self.assertEqual(s_def.queue_cadence_sec, 15.0)
        self.assertEqual(s_def.backlog_cadence_sec, 180.0)
        self.assertEqual(s_def.cleanup_cadence_sec, 600.0)
        self.assertEqual(s_def.backlog_episode_grace_sec, 1800.0)

        with mock.patch.dict(os.environ, {"MEDIA_SYNC_BACKLOG_CADENCE_SEC": "-5"}, clear=True):
            self.assertTrue(any("MEDIA_SYNC_BACKLOG_CADENCE_SEC" in e for e in SyncSettings.from_env().validate()))
        with mock.patch.dict(os.environ, {"MEDIA_SYNC_QUEUE_CADENCE_SEC": "nan"}, clear=True):
            self.assertTrue(any("MEDIA_SYNC_QUEUE_CADENCE_SEC" in e for e in SyncSettings.from_env().validate()))
        for bad_cd in ("nan", "inf", "-inf", "59.9"):
            with mock.patch.dict(os.environ, {"MEDIA_SYNC_BACKLOG_SEARCH_COOLDOWN_SEC": bad_cd}, clear=True):
                self.assertTrue(
                    any("MEDIA_SYNC_BACKLOG_SEARCH_COOLDOWN_SEC" in e for e in SyncSettings.from_env().validate()),
                    f"expected validation error for MEDIA_SYNC_BACKLOG_SEARCH_COOLDOWN_SEC={bad_cd}",
                )
        for ok_cd in ("60", "21600"):
            with mock.patch.dict(os.environ, {"MEDIA_SYNC_BACKLOG_SEARCH_COOLDOWN_SEC": ok_cd}, clear=True):
                self.assertEqual(SyncSettings.from_env().validate(), [])


if __name__ == "__main__":
    unittest.main()
