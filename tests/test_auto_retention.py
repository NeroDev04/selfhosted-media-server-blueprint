"""Unit & simulated-time-progression tests for opt-in automatic 3-stage retention & parity fixes."""

from __future__ import annotations

import dataclasses
import datetime
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import media_sync  # noqa: E402
from toolkit.sync_auto_retention import (  # noqa: E402
    movie_initial_import_dt,
    priority_sort_key,
    run_auto_retention_task,
    season_initial_import_dt,
)
from toolkit.sync_clients import (  # noqa: E402
    ArrApiClient,
    DownloaderClient,
    JellyfinApiClient,
    MaintainerrClient,
    RequestClient,
)
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_tasks import run_favorite_sync_task, run_unfound_movies_task  # noqa: E402

UTC = datetime.timezone.utc


class _FakeGuard:
    def __init__(self, ok: bool = True, jit_ok: bool = True) -> None:
        self.ok = ok
        self.jit_ok = jit_ok

    def verify_integrity(self):
        return (self.ok, [] if self.ok else ["mount missing"])

    def jit_write_probe(self):
        return (self.jit_ok, [] if self.jit_ok else ["ro fs"])


class _FakeRadarr:
    def __init__(self, movies: list[dict], history: dict[int, list[dict]] | None = None, tags: dict[int, str] | None = None) -> None:
        self.configured = True
        self._movies = movies
        self._history = history or {}
        self._tags = tags or {}
        self.deleted: list[tuple[int, bool]] = []
        self.delete_ok = True
        self.history_fail = False

    def library(self, endpoint: str):
        return self._movies if endpoint == "/api/v3/movie" else None

    def tags(self):
        return self._tags

    def movie_history(self, mid: int):
        if self.history_fail:
            return None
        return self._history.get(mid, [])

    def delete_movie(self, mid: int, *, delete_files: bool = True):
        if not self.delete_ok:
            return False
        self.deleted.append((mid, delete_files))
        return True


class _FakeSonarr:
    def __init__(self, series: list[dict], episodes: dict[int, list[dict]] | None = None, efiles: dict[int, list[dict]] | None = None, history: dict[int, list[dict]] | None = None, tags: dict[int, str] | None = None) -> None:
        self.configured = True
        self._series = series
        self._eps = episodes or {}
        self._efiles = efiles or {}
        self._hist = history or {}
        self._tags = tags or {}
        self.unmonitored: list[tuple[int, int]] = []
        self.deleted_files: list[int] = []
        self.deleted_series: list[int] = []
        self.fail_file_ids: set[int] = set()

    def library(self, endpoint: str):
        return self._series if endpoint == "/api/v3/series" else None

    def tags(self):
        return self._tags

    def episodes(self, sid: int):
        return self._eps.get(sid, [])

    def episode_files(self, sid: int):
        return self._efiles.get(sid, [])

    def series_import_history(self, sid: int):
        return self._hist.get(sid, [])

    def unmonitor_season(self, sid: int, snum: int) -> bool:
        self.unmonitored.append((sid, snum))
        return True

    def delete_episode_file(self, fid: int) -> bool:
        if fid in self.fail_file_ids:
            return False
        self.deleted_files.append(fid)
        return True

    def delete_series(self, sid: int, *, delete_files: bool = True) -> bool:
        self.deleted_series.append(sid)
        return True


class _FakeJellyfin:
    def __init__(self, users: list[dict] | None = None, series_items: list[dict] | None = None, watch_items: dict[str, list[dict]] | None = None, sessions: list[dict] | None = None) -> None:
        self.configured = True
        self._users = users if users is not None else [{"Id": "u1", "Name": "alice"}, {"Id": "u2", "Name": "bob"}]
        self._series = series_items if series_items is not None else []
        self._watch = watch_items or {}
        self._sessions = sessions if sessions is not None else []
        self.refreshed = 0
        self.sessions_fail = False
        self.watch_fail = False

    def users(self):
        return self._users

    def items(self, item_types: str = ""):
        return self._series

    def user_watch_items(self, uid: str):
        if self.watch_fail:
            return None
        return self._watch.get(uid, [])

    def sessions(self):
        if self.sessions_fail:
            return None
        return self._sessions

    def trigger_refresh(self) -> bool:
        self.refreshed += 1
        return True


class _FakeMaint:
    def __init__(self, configured: bool = False, busy: bool = False, exclusions: list[dict] | None = None) -> None:
        self.configured = configured
        self.busy = busy
        self._excl = exclusions or []

    def execution_status(self):
        return {"processingQueue": self.busy}

    def exclusions(self):
        return self._excl


class _FakeSeerr:
    def __init__(self, configured: bool = False) -> None:
        self.configured = configured
        self.deleted_media: list[int] = []
        self.deleted_reqs: list[int] = []

    def delete_media(self, mid):
        self.deleted_media.append(mid)
        return True

    def delete_request(self, rid):
        self.deleted_reqs.append(rid)
        return True


class _FakeSab:
    def __init__(self) -> None:
        self.configured = True
        self.pauses = 0
        self.resumes = 0

    def pause(self) -> bool:
        self.pauses += 1
        return True

    def resume(self) -> bool:
        self.resumes += 1
        return True


class _StubHttp:
    def __init__(self, responses: dict[str, tuple[int, object]] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, url: str, **_kwargs):
        self.calls.append((method, url))
        for pat, resp in self.responses.items():
            if pat in url:
                return resp[0], resp[1], None
        return 200, {}, None


class TestAutoRetentionDefaultsAndHelpers(unittest.TestCase):
    def test_defaults_strictly_off(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            s = SyncSettings.from_env()
        self.assertFalse(s.enable_auto_retention)
        self.assertFalse(s.auto_retention_confirm_irreversible)
        self.assertFalse(s.auto_retention_allow_delete_last_season)
        self.assertEqual(s.auto_retention_max_per_cycle, 1)
        self.assertEqual(s.retention_min_days, 60)
        self.assertFalse(s.favorite_sync_remove_unfavorited)
        self.assertEqual(s.validate(), [])

    def test_new_client_helpers(self) -> None:
        series_state = {"id": 5, "seasons": [{"seasonNumber": 1, "monitored": True}]}
        ep_state = [{"id": 501, "seasonNumber": 1, "monitored": True}]

        class _StatefulHttp:
            def __init__(self) -> None:
                self.calls: list[tuple[str, str]] = []

            def request(self, method: str, url: str, data=None, **_kwargs):
                self.calls.append((method, url))
                if "/Users/u1/Items" in url:
                    return 200, {"Items": [{"Id": "1"}]}, None
                if "/api/v3/history/movie" in url:
                    return 200, [{"eventType": "downloadFolderImported"}], None
                if "/api/v3/history/series" in url:
                    return 200, [], None
                if "/api/v3/episode/monitor" in url and method == "PUT":
                    ids = set((data or {}).get("episodeIds") or [])
                    for ep in ep_state:
                        if ep["id"] in ids:
                            ep["monitored"] = bool((data or {}).get("monitored", False))
                    return 200, [], None
                if "/api/v3/episode?" in url:
                    return 200, [dict(ep) for ep in ep_state], None
                if "/api/v3/series/5" in url:
                    if method == "PUT" and isinstance(data, dict):
                        series_state["seasons"] = list(data.get("seasons") or [])
                        return 200, dict(series_state), None
                    return 200, {"id": 5, "seasons": [dict(sn) for sn in series_state["seasons"]]}, None
                if "/api/rules/execute/status" in url:
                    return 200, {"processingQueue": False}, None
                return 200, {}, None

        http = _StatefulHttp()
        jf = JellyfinApiClient("http://jf.invalid:8096", "k", http=http)
        self.assertEqual(jf.user_watch_items("u1"), [{"Id": "1"}])
        arr = ArrApiClient("http://arr.invalid:7878", "k", service="radarr", http=http)
        self.assertEqual(len(arr.movie_history(1) or []), 1)
        self.assertEqual(arr.series_import_history(5), [])
        self.assertTrue(arr.unmonitor_season(5, 1))
        self.assertTrue(any(m == "PUT" and "/api/v3/episode/monitor" in u for m, u in http.calls))
        self.assertFalse(ep_state[0]["monitored"])
        self.assertFalse(series_state["seasons"][0]["monitored"])
        self.assertTrue(arr.delete_movie(1, delete_files=True))
        self.assertTrue(arr.delete_series(5, delete_files=True))
        seerr = RequestClient("http://seerr.invalid:5055", "k", http=http)
        self.assertTrue(seerr.delete_media(42))
        maint = MaintainerrClient("http://m.invalid:6246", http=http)
        self.assertEqual(maint.execution_status(), {"processingQueue": False})
        self.assertTrue(maint.remove_from_collection(1, "ms-9"))
        self.assertTrue(DownloaderClient.is_throttled({"speedlimit_abs": "15728640"}))
        self.assertFalse(DownloaderClient.is_throttled({"speedlimit_abs": "0", "speedlimit": "100"}))

    def test_initial_import_upgrade_vs_real_delete_and_no_fallback(self) -> None:
        base = datetime.datetime(2026, 1, 1, tzinfo=UTC)
        # Upgrade on day 55 MUST NOT reset clock -> initial import remains day 0
        m_upg = {"id": 1, "hasFile": True, "added": "2020-01-01T00:00:00Z", "movieFile": {"dateAdded": "2026-02-25T00:00:00Z"}}
        h_upg = [
            {"eventType": "downloadFolderImported", "date": "2026-01-01T00:00:00Z"},
            {"eventType": "movieFileDeleted", "date": "2026-02-24T00:00:00Z", "data": {"reason": "Upgrade"}},
            {"eventType": "downloadFolderImported", "date": "2026-02-25T00:00:00Z"},
        ]
        self.assertEqual(movie_initial_import_dt(m_upg, h_upg), base)

        # Real non-upgrade deletion on day 54 + re-import on day 55 MUST reset clock
        h_real = [
            {"eventType": "downloadFolderImported", "date": "2026-01-01T00:00:00Z"},
            {"eventType": "movieFileDeleted", "date": "2026-02-24T00:00:00Z", "data": {"reason": "Manual"}},
            {"eventType": "downloadFolderImported", "date": "2026-02-25T00:00:00Z"},
        ]
        self.assertEqual(movie_initial_import_dt(m_upg, h_real), datetime.datetime(2026, 2, 25, tzinfo=UTC))

        # Missing file dateAdded + empty history -> NO fallback to movie.added (FAR_FUTURE!)
        m_nodate = {"id": 2, "hasFile": True, "added": "2020-01-01T00:00:00Z", "movieFile": {}}
        self.assertEqual(movie_initial_import_dt(m_nodate, []), datetime.datetime.max.replace(tzinfo=UTC))

        # Season uses max initial import across episodes; missing ONE fails closed
        s_files = [{"id": 10, "dateAdded": "2026-01-01T00:00:00Z"}, {"id": 11, "dateAdded": ""}]
        self.assertEqual(season_initial_import_dt(s_files, [], []), datetime.datetime.max.replace(tzinfo=UTC))


class TestAutoRetentionTimeProgressionAndSafety(unittest.TestCase):
    def _opt_in_settings(self, media: Path, **kw) -> SyncSettings:
        return SyncSettings(
            media_dir=str(media),
            dry_run=False,
            retention_delete_enabled=True,
            enable_auto_retention=True,
            auto_retention_confirm_irreversible=True,
            retention_min_days=60,
            inactive_watch_days=60,
            storage_stage1_trigger_pct=80.0,
            storage_stage1_target_pct=75.0,
            storage_stage2_trigger_pct=90.0,
            storage_stage2_target_pct=85.0,
            storage_stage2_min_age_hours=24.0,
            storage_stage3_trigger_pct=95.0,
            storage_stage3_target_pct=92.0,
            **kw,
        )

    def test_day59_vs_day60_upgrade_reset_stage2_order_and_stage3_sab_pause_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td) / "media"
            mv_dir = media / "movies" / "Alpha"
            mv_dir.mkdir(parents=True)
            mv_file = mv_dir / "Alpha.mkv"
            mv_file.write_bytes(b"X" * 16)
            mv_watched_dir = media / "movies" / "Beta"
            mv_watched_dir.mkdir(parents=True)
            (mv_watched_dir / "Beta.mkv").write_bytes(b"Y" * 16)

            d0 = datetime.datetime(2026, 1, 1, tzinfo=UTC)
            movies = [
                {"id": 1, "title": "Alpha", "tmdbId": 11, "hasFile": True, "path": str(mv_dir), "sizeOnDisk": 500, "tags": [], "movieFile": {"dateAdded": "2026-02-20T00:00:00Z", "path": str(mv_file)}},
                {"id": 2, "title": "Beta", "tmdbId": 22, "hasFile": True, "path": str(mv_watched_dir), "sizeOnDisk": 400, "tags": [], "movieFile": {"dateAdded": "2026-02-15T00:00:00Z"}},
            ]
            hist = {
                # Alpha upgraded on day 50 -> initial import stays Jan 1!
                1: [
                    {"eventType": "downloadFolderImported", "date": "2026-01-01T00:00:00Z"},
                    {"eventType": "movieFileDeleted", "date": "2026-02-19T00:00:00Z", "data": {"reason": "Upgrade"}},
                    {"eventType": "downloadFolderImported", "date": "2026-02-20T00:00:00Z"},
                ],
                # Beta imported Feb 15 (< 60d in March), watched Feb 20
                2: [{"eventType": "downloadFolderImported", "date": "2026-02-15T00:00:00Z"}],
            }
            watch = {
                "u1": [
                    {"Type": "Movie", "ProviderIds": {"Tmdb": "22"}, "UserData": {"Played": True, "LastPlayedDate": "2026-02-20T00:00:00Z", "IsFavorite": False}},
                ]
            }
            s = self._opt_in_settings(media)
            gstate: dict = {"emergency_stage": 0, "sab_paused_by_guardian": False, "failed_cooldowns": {}}
            journal: list[dict] = []
            saved: list[str] = []

            # Day 59, Stage 1 (82%) -> Alpha TOO YOUNG, zero deletes!
            r59 = run_auto_retention_task(
                radarr=_FakeRadarr(movies, hist), sonarr=_FakeSonarr([]), jellyfin=_FakeJellyfin(watch_items=watch),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=82, active_terms=set(),
                guardian_state=gstate, journal=journal, apply_actions=True,
                now_dt=d0 + datetime.timedelta(days=59), now_ts=1000.0,
            )
            self.assertTrue(r59["ok"] and r59["deleted"] == [] and r59["stats"]["too_young"] == 2)

            # Day 60, Stage 1 (82%) -> Alpha eligible (upgrade did NOT reset clock!), max 1 delete, NO plan_sha256 required!
            rad = _FakeRadarr(movies, hist)
            seerr = _FakeSeerr(configured=True)
            jf = _FakeJellyfin(watch_items=watch)
            r60 = run_auto_retention_task(
                radarr=rad, sonarr=_FakeSonarr([]), jellyfin=jf, maintainerr=_FakeMaint(), seerr=seerr,
                sab=_FakeSab(), guard=_FakeGuard(), settings=s,
                seerr_requests=[{"id": 9, "type": "movie", "status": 2, "media": {"id": 90, "tmdbId": 11, "status": 5}}],
                total_bytes=100, used_bytes=82, active_terms=set(),
                guardian_state=gstate, journal=journal, persist_state_fn=lambda: (saved.append("persisted") or True),
                apply_actions=True, now_dt=d0 + datetime.timedelta(days=60), now_ts=2000.0,
            )
            self.assertTrue(r60["ok"] and len(r60["deleted"]) == 1)
            self.assertEqual(rad.deleted, [(1, True)])
            self.assertEqual(seerr.deleted_media, [90])
            self.assertEqual(jf.refreshed, 1)
            self.assertEqual(journal[0]["status"], "deleted")
            self.assertGreaterEqual(len(saved), 2)

            # Stage 2 (91%) prefers watched < 60d (Beta, tier=5) over unwatched < 60d (Gamma, tier=7)
            gm_dir = media / "movies" / "Gamma"
            gm_dir.mkdir(parents=True)
            (gm_dir / "Gamma.mkv").write_bytes(b"Z" * 16)
            m_s2 = [
                movies[1],
                {"id": 3, "title": "Gamma", "tmdbId": 33, "hasFile": True, "path": str(gm_dir), "sizeOnDisk": 900, "tags": [], "movieFile": {"dateAdded": "2026-02-10T00:00:00Z"}},
            ]
            h_s2 = {2: hist[2], 3: [{"eventType": "downloadFolderImported", "date": "2026-02-10T00:00:00Z"}]}
            p_s2 = run_auto_retention_task(
                radarr=_FakeRadarr(m_s2, h_s2), sonarr=_FakeSonarr([]), jellyfin=_FakeJellyfin(watch_items=watch),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=91, active_terms=set(),
                guardian_state={"emergency_stage": 0}, apply_actions=False,
                now_dt=datetime.datetime(2026, 3, 2, tzinfo=UTC), now_ts=3000.0,
            )
            self.assertEqual(p_s2["proposals"][0]["title"], "Beta")
            self.assertEqual(p_s2["proposals"][0]["tier"], 5)

            # Stage 3 (96%) with ONLY favorites left -> pauses SABnzbd, then resumes below 92%!
            fav_watch = {"u2": [{"Type": "Movie", "ProviderIds": {"Tmdb": "22"}, "UserData": {"IsFavorite": True}}]}
            sab = _FakeSab()
            g_s3: dict = {"emergency_stage": 0, "sab_paused_by_guardian": False, "failed_cooldowns": {}}
            r_s3 = run_auto_retention_task(
                radarr=_FakeRadarr([movies[1]], hist), sonarr=_FakeSonarr([]),
                jellyfin=_FakeJellyfin(watch_items=fav_watch), maintainerr=_FakeMaint(), seerr=_FakeSeerr(),
                sab=sab, guard=_FakeGuard(), settings=s, seerr_requests=[],
                total_bytes=100, used_bytes=96, active_terms=set(),
                guardian_state=g_s3, apply_actions=True,
                now_dt=datetime.datetime(2026, 3, 2, tzinfo=UTC), now_ts=4000.0,
            )
            self.assertTrue(r_s3["pause_downloader"] and g_s3["sab_paused_by_guardian"])
            self.assertEqual(sab.pauses, 1)
            self.assertEqual(r_s3["deleted"], [])

            r_rec = run_auto_retention_task(
                radarr=_FakeRadarr([movies[1]], hist), sonarr=_FakeSonarr([]),
                jellyfin=_FakeJellyfin(watch_items=fav_watch), maintainerr=_FakeMaint(), seerr=_FakeSeerr(),
                sab=sab, guard=_FakeGuard(), settings=s, seerr_requests=[],
                total_bytes=100, used_bytes=90, active_terms=set(),
                guardian_state=g_s3, apply_actions=True,
                now_dt=datetime.datetime(2026, 3, 2, tzinfo=UTC), now_ts=4100.0,
            )
            self.assertTrue(r_rec["resumed_downloader"] and not g_s3["sab_paused_by_guardian"])
            self.assertEqual(sab.resumes, 1)

    def test_season_first_binge_last_season_episode_fav_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td) / "media"
            sdir = media / "tv" / "ShowOne"
            sdir.mkdir(parents=True)
            f1 = sdir / "s1e1.mkv"
            f2 = sdir / "s2e1.mkv"
            f1.write_bytes(b"1" * 16)
            f2.write_bytes(b"2" * 16)

            series = [{"id": 10, "title": "ShowOne", "tvdbId": 777, "path": str(sdir), "tags": [], "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}]}]
            eps = {10: [{"id": 101, "seasonNumber": 1, "episodeFileId": 1001}, {"id": 102, "seasonNumber": 2, "episodeFileId": 1002}]}
            efiles = {10: [{"id": 1001, "seasonNumber": 1, "path": str(f1), "size": 500, "dateAdded": "2025-01-01T00:00:00Z"}, {"id": 1002, "seasonNumber": 2, "path": str(f2), "size": 500, "dateAdded": "2025-01-01T00:00:00Z"}]}
            shist = {10: []}
            now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)
            s = self._opt_in_settings(media)

            # Binge: Season 1 watched 5d ago protects unwatched Season 2; Season 1 itself protected by recent_watch
            binge_watch = {
                "u1": [{"Type": "Episode", "SeriesId": "jf-10", "SeriesName": "ShowOne", "ParentIndexNumber": 1, "UserData": {"Played": True, "LastPlayedDate": "2026-03-27T00:00:00Z"}}]
            }
            rb = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles, shist),
                jellyfin=_FakeJellyfin(series_items=[{"Id": "jf-10", "ProviderIds": {"Tvdb": "777"}}], watch_items=binge_watch),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertEqual(rb["deleted"], [])
            self.assertEqual(rb["stats"]["binge"], 1)

            # Episode-level favorite by second non-service user protects entire series
            epfav_watch = {
                "u2": [{"Type": "Episode", "SeriesId": "jf-10", "SeriesName": "ShowOne", "ParentIndexNumber": 1, "UserData": {"IsFavorite": True}}]
            }
            rf = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles, shist),
                jellyfin=_FakeJellyfin(series_items=[{"Id": "jf-10", "ProviderIds": {"Tvdb": "777"}}], watch_items=epfav_watch),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertEqual(rf["deleted"], [])
            self.assertGreaterEqual(rf["stats"]["favorites"], 1)

            # Clean multi-season delete removes Season 1 ONLY via unmonitor_season + delete_episode_file + single-season Seerr req
            son = _FakeSonarr(series, eps, efiles, shist)
            seerr = _FakeSeerr(configured=True)
            rs = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son,
                jellyfin=_FakeJellyfin(series_items=[{"Id": "jf-10", "ProviderIds": {"Tvdb": "777"}}]),
                maintainerr=_FakeMaint(), seerr=seerr, sab=_FakeSab(), guard=_FakeGuard(),
                settings=s,
                seerr_requests=[{"id": 55, "type": "tv", "status": 2, "media": {"id": 88, "tvdbId": 777, "status": 5}, "seasons": [{"seasonNumber": 1}]}],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(rs["ok"] and rs["deleted"][0]["kind"] == "season" and rs["deleted"][0]["season_number"] == 1)
            self.assertEqual(son.unmonitored, [(10, 1)])
            self.assertEqual(son.deleted_files, [1001])
            self.assertEqual(son.deleted_series, [])
            self.assertEqual(seerr.deleted_reqs, [55])

            # Last/only season blocked unless auto_retention_allow_delete_last_season=True
            single_s = [{**series[0], "seasons": [{"seasonNumber": 1, "monitored": True}]}]
            single_ef = {10: [efiles[10][0]]}
            single_ep = {10: [eps[10][0]]}
            r_last_blk = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(single_s, single_ep, single_ef, shist),
                jellyfin=_FakeJellyfin(), maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(),
                guard=_FakeGuard(), settings=s, seerr_requests=[], total_bytes=100, used_bytes=85,
                active_terms=set(), guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertEqual(r_last_blk["deleted"], [])
            self.assertEqual(r_last_blk["stats"]["last_season_guarded"], 1)

            # Missing irreversible confirmation blocks!
            s_noconf = SyncSettings(**{**s.__dict__, "auto_retention_confirm_irreversible": False})
            r_nc = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles, shist),
                jellyfin=_FakeJellyfin(), maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(),
                guard=_FakeGuard(), settings=s_noconf, seerr_requests=[], total_bytes=100, used_bytes=85,
                active_terms=set(), guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_nc["blocked"] and r_nc["reason"] == "irreversible_confirmation_required")

            # Maintainerr busy fails closed
            r_mb = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles, shist),
                jellyfin=_FakeJellyfin(), maintainerr=_FakeMaint(configured=True, busy=True), seerr=_FakeSeerr(),
                sab=_FakeSab(), guard=_FakeGuard(), settings=s, seerr_requests=[], total_bytes=100, used_bytes=85,
                active_terms=set(), guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_mb["blocked"] and r_mb["reason"] == "maintainerr_busy_or_unavailable")

            # Failed delete sets 6h cooldown and prevents immediate retry loop
            son_fail = _FakeSonarr(series, eps, efiles, shist)
            son_fail.fail_file_ids.add(1001)
            gs_cd: dict = {}
            r_fd = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son_fail, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state=gs_cd, apply_actions=True, now_dt=now_dt, now_ts=5000.0,
            )
            self.assertFalse(r_fd["ok"])
            self.assertIn("season:10:1", gs_cd["failed_cooldowns"])

            # Drift between initial scan and JIT re-check aborts with 0 deletes
            jf_drift = _FakeJellyfin(series_items=[{"Id": "jf-10", "ProviderIds": {"Tvdb": "777"}}])
            calls = {"n": 0}
            orig_sess = jf_drift.sessions

            def _drift_sessions():
                calls["n"] += 1
                if calls["n"] >= 2:
                    return [{"NowPlayingItem": {"SeriesName": "ShowOne"}}]
                return orig_sess()

            jf_drift.sessions = _drift_sessions  # type: ignore[method-assign]
            son_d = _FakeSonarr(series, eps, efiles, shist)
            r_dr = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son_d, jellyfin=jf_drift,
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=6000.0,
            )
            self.assertEqual(son_d.deleted_files, [])
            self.assertTrue(any("policy_drifted_before_delete" in e for e in r_dr["errors"]))

    def test_security_review_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td) / "media"
            sdir = media / "tv" / "SpecialShow"
            sdir.mkdir(parents=True)
            f0 = sdir / "s0e1.mkv"
            f1 = sdir / "s1e1.mkv"
            f2 = sdir / "s2e1.mkv"
            for f in (f0, f1, f2):
                f.write_bytes(b"V" * 16)
            series = [{"id": 20, "title": "SpecialShow", "tvdbId": 888, "path": str(sdir), "tags": [], "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}]}]
            eps = {20: [{"id": 200, "seasonNumber": 0, "episodeFileId": 2000}, {"id": 201, "seasonNumber": 1, "episodeFileId": 2001}, {"id": 202, "seasonNumber": 2, "episodeFileId": 2002}]}
            efiles = {20: [
                {"id": 2000, "seasonNumber": 0, "path": str(f0), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
                {"id": 2001, "seasonNumber": 1, "path": str(f1), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
                {"id": 2002, "seasonNumber": 2, "path": str(f2), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
            ]}
            now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)
            s = self._opt_in_settings(media)

            # 1. Specials (seasonNumber=0) MUST stay separate from season 1!
            r_sp = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles),
                jellyfin=_FakeJellyfin(), maintainerr=_FakeMaint(), seerr=_FakeSeerr(),
                sab=_FakeSab(), guard=_FakeGuard(), settings=s, seerr_requests=[],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=False, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertEqual(r_sp["proposals"][0]["season_number"], 0)

            # 2. Missing episode file path MUST NOT fall back to series folder
            ef_nopath = {20: [{**ef, "path": ""} if ef["id"] == 2000 else ef for ef in efiles[20]]}
            r_np = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, ef_nopath),
                jellyfin=_FakeJellyfin(), maintainerr=_FakeMaint(), seerr=_FakeSeerr(),
                sab=_FakeSab(), guard=_FakeGuard(), settings=s, seerr_requests=[],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=False, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertGreaterEqual(r_np["stats"]["unsafe_path"], 1)

            # 3. Unresolved favorite parent fails closed
            jf_unres = _FakeJellyfin(watch_items={"u1": [{"Type": "Episode", "SeriesId": "missing-id", "UserData": {"IsFavorite": True}}]})
            r_ur = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles),
                jellyfin=jf_unres, maintainerr=_FakeMaint(), seerr=_FakeSeerr(),
                sab=_FakeSab(), guard=_FakeGuard(), settings=s, seerr_requests=[],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=False, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_ur["blocked"] and r_ur["reason"] == "favorite_parent_unresolved")

            # 4. Dry-run MUST NOT mutate guardian_state emergency_stage
            gs_dry = {"emergency_stage": 0, "emergency_active": False}
            run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles),
                jellyfin=_FakeJellyfin(), maintainerr=_FakeMaint(), seerr=_FakeSeerr(),
                sab=_FakeSab(), guard=_FakeGuard(), settings=s, seerr_requests=[],
                total_bytes=100, used_bytes=96, active_terms=set(),
                guardian_state=gs_dry, apply_actions=False, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertEqual(gs_dry["emergency_stage"], 0)

            # 5. Live playback SeriesId match protects even without SeriesName
            jf_sid = _FakeJellyfin(
                series_items=[{"Id": "jf-20", "ProviderIds": {"Tvdb": "888"}}],
                sessions=[{"NowPlayingItem": {"Name": "Ep", "SeriesId": "jf-20"}}],
            )
            r_sid = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles),
                jellyfin=jf_sid, maintainerr=_FakeMaint(), seerr=_FakeSeerr(),
                sab=_FakeSab(), guard=_FakeGuard(), settings=s, seerr_requests=[],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=False, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertEqual(r_sid["proposals"], [])
            self.assertEqual(r_sid["stats"]["active_stream"], 1)

            # 6. Historical In-Progress is protected in Stage 2, lifted for non-favorites in Stage 3 (distinct from live playback!)
            s_all = dataclasses.replace(s, auto_retention_max_per_cycle=5)
            jf_hist_ip = _FakeJellyfin(
                series_items=[{"Id": "jf-20", "ProviderIds": {"Tvdb": "888"}}],
                watch_items={"u1": [{"Type": "Episode", "SeriesId": "jf-20", "ParentIndexNumber": 0, "UserData": {"PlaybackPositionTicks": 5000}}]},
            )
            r_ip2 = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles),
                jellyfin=jf_hist_ip, maintainerr=_FakeMaint(), seerr=_FakeSeerr(),
                sab=_FakeSab(), guard=_FakeGuard(), settings=s_all, seerr_requests=[],
                total_bytes=100, used_bytes=91, active_terms=set(),
                guardian_state={}, apply_actions=False, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertFalse(any(p["season_number"] == 0 for p in r_ip2["proposals"]))

            r_ip3 = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles),
                jellyfin=jf_hist_ip, maintainerr=_FakeMaint(), seerr=_FakeSeerr(),
                sab=_FakeSab(), guard=_FakeGuard(), settings=s_all, seerr_requests=[],
                total_bytes=100, used_bytes=96, active_terms=set(),
                guardian_state={}, apply_actions=False, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(any(p["season_number"] == 0 and p["tier"] == 8 for p in r_ip3["proposals"]))

            # 7. Partial episode delete sets res["partial_failure"] = True
            ef_two = {20: [efiles[20][0], {"id": 2003, "seasonNumber": 0, "path": str(f0), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"}, efiles[20][1], efiles[20][2]]}
            son_p = _FakeSonarr(series, eps, ef_two)
            son_p.fail_file_ids.add(2003)
            r_pf = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son_p, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertFalse(r_pf["ok"])
            self.assertTrue(r_pf["partial_failure"])

    def test_unfound_bidirectional_fav_sync_and_startup_throttle_reconcile(self) -> None:
        # Unfound skips announced / unavailable / queued movies
        now = datetime.datetime(2026, 3, 1, tzinfo=UTC).timestamp()
        old = "2026-02-01T00:00:00Z"
        unf = run_unfound_movies_task(
            movies=[
                {"id": 1, "title": "Announced", "monitored": True, "hasFile": False, "status": "announced", "added": old},
                {"id": 2, "title": "Queued", "monitored": True, "hasFile": False, "status": "released", "isAvailable": True, "added": old},
                {"id": 3, "title": "Missing", "monitored": True, "hasFile": False, "status": "released", "isAvailable": True, "added": old},
            ],
            alerted_ids=set(), grace_sec=3600.0, now=now, queued_movie_ids={2},
        )
        self.assertEqual([a["id"] for a in unf["alerts"]], [3])

        # Bidirectional favorite sync removes unfavorited tag & fails closed when user_favorites returns None
        class _JF:
            configured = True
            def __init__(self, favs): self._favs = favs
            def users(self): return [{"Id": "u1", "Name": "alice"}]
            def user_favorites(self, _uid): return self._favs

        class _Arr:
            configured = True
            def __init__(self): self.updated = []
            def library(self, _ep): return [{"id": 7, "title": "OldFav", "tmdbId": 99, "tags": [3]}]
            def tags(self): return {3: "favorite"}
            def ensure_tag(self, _lbl): return 3
            def update_item(self, _ep, payload): self.updated.append(payload); return True

        arr_ok = _Arr()
        fs_rm = run_favorite_sync_task(
            jellyfin=_JF([]), radarr=arr_ok, sonarr=mock.Mock(configured=False),
            excluded_usernames=frozenset(), favorite_tag="favorite", apply_actions=True, remove_unfavorited=True,
        )
        self.assertEqual(len(fs_rm["applied"]), 1)
        self.assertEqual(fs_rm["applied"][0]["action"], "remove")
        self.assertEqual(arr_ok.updated[0]["tags"], [])

        arr_safe = _Arr()
        fs_fail = run_favorite_sync_task(
            jellyfin=_JF(None), radarr=arr_safe, sonarr=mock.Mock(configured=False),
            excluded_usernames=frozenset(), favorite_tag="favorite", apply_actions=True, remove_unfavorited=True,
        )
        self.assertTrue(fs_fail["blocked"])
        self.assertEqual(arr_safe.updated, [])

        # Idle startup throttle reconcile clears leftover speedlimit on a healthy mount
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / ".mount_ok").write_text("ok\n", encoding="utf-8")
            s = SyncSettings(
                data_dir=td, media_dir=td, require_separate_device=False,
                state_file=str(Path(td) / "st.json"),
                sabnzbd_url="http://sab.invalid:8080", sabnzbd_key="k",
                dry_run=False, sab_throttle_enabled=True,
            )
            rt = media_sync.MediaSyncRuntime(s, apply=True)
            rt.sab = mock.Mock(configured=True, is_throttled=DownloaderClient.is_throttled)
            rt.sab.queue.return_value = {"slots": [], "speedlimit_abs": "15728640"}
            rt.sab.get_misc_config.return_value = {}
            rt.sab.set_speedlimit.return_value = True
            res = rt.run_cycle()
            self.assertEqual(res["throttle"]["reason"], "startup_reconcile_idle")
            rt.sab.set_speedlimit.assert_called_once_with("0")


if __name__ == "__main__":
    unittest.main()
