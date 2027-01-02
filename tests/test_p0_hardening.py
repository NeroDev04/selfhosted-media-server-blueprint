"""Regression tests for the P0 hardening block (fail-closed safety & parity invariants).

Covers P0-1 through P0-6 exclusively with synthetic fixtures and isolated temporary directories:
  - P0-1: Sonarr unmonitor_season() episode-level bulk API + readback verification
  - P0-2: Seerr cleanup/deletion matching strictly by media type + positive IDs + season scope
  - P0-3: Fail-closed season numbers, unresolved favorite parents, missing UserData, Seerr pagination
  - P0-4: Explicit Jellyfin Fields, two-pass Series indexing, fresh JIT active_terms/seerr recheck
  - P0-5: SABnzbd dynamic throttling (0 limit, Tailscale, empty IP, paused/PlayMethod/Audio, streak, cooldown, opt-out)
  - P0-6: Base storage/mount/canary blocking without Scan-Guard, OSError guard, loop crash isolation & redacted logs
"""

from __future__ import annotations

import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import media_sync  # noqa: E402
from toolkit.storage import StorageGuard  # noqa: E402
from toolkit.sync_auto_retention import _read_watch_state, run_auto_retention_task  # noqa: E402
from toolkit.sync_clients import ArrApiClient, DownloaderClient, JellyfinApiClient, RequestClient  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_queue import (  # noqa: E402
    TIER_HEAVY,
    TIER_MODERATE,
    TIER_UNLIMITED,
    _is_local_ip,
    classify_jellyfin_sessions,
    plan_throttle_tier,
)
from toolkit.sync_tasks import run_deletion_sync_task, run_maintainerr_guard_task  # noqa: E402

UTC = datetime.timezone.utc
SYNTH_SECRET = "SYNTH_P0_SECRET_DO_NOT_LOG_98765"


class _FakeGuard:
    def __init__(self, *, ok: bool = True, jit_ok: bool = True) -> None:
        self._ok = ok
        self._jit_ok = jit_ok

    def verify_integrity(self):
        return self._ok, ([] if self._ok else ["mount missing"])

    def jit_write_probe(self):
        return self._jit_ok, ([] if self._jit_ok else ["jit failed"])


class _FakeMaint:
    configured = False


class _FakeSeerr:
    def __init__(self, *, configured: bool = False) -> None:
        self.configured = configured
        self.deleted_reqs: list[int] = []
        self.deleted_media: list[int] = []

    def delete_request(self, rid: int) -> bool:
        self.deleted_reqs.append(rid)
        return True

    def delete_media(self, mid: int) -> bool:
        self.deleted_media.append(mid)
        return True


class _FakeSab:
    def __init__(self, *, configured: bool = True, pause_result=True, resume_result=True) -> None:
        self.configured = configured
        self.pause_result = pause_result
        self.resume_result = resume_result
        self.paused = 0
        self.resumed = 0

    def pause(self):
        self.paused += 1
        return self.pause_result

    def resume(self):
        self.resumed += 1
        return self.resume_result


class _FakeRadarr:
    def __init__(self, movies: list[dict], hist: dict[int, list[dict]] | None = None, tags: dict[int, str] | None = None) -> None:
        self.configured = bool(movies)
        self._movies = movies
        self._hist = hist or {}
        self._tags = tags or {}
        self.deleted: list[int] = []

    def library(self, endpoint: str):
        return self._movies if endpoint == "/api/v3/movie" else None

    def tags(self):
        return self._tags

    def movie_history(self, mid: int):
        return self._hist.get(mid, [])

    def delete_movie(self, mid: int, *, delete_files: bool = True) -> bool:
        self.deleted.append(mid)
        return True


class _FakeSonarr:
    def __init__(
        self,
        series: list[dict],
        eps: dict[int, list[dict]],
        efiles: dict[int, list[dict]],
        hist: dict[int, list[dict]] | None = None,
        *,
        unmonitor_ok: bool = True,
    ) -> None:
        self.configured = bool(series)
        self._series = series
        self._eps = eps
        self._efiles = efiles
        self._hist = hist or {}
        self.unmonitor_ok = unmonitor_ok
        self.unmonitored: list[tuple[int, int]] = []
        self.deleted_files: list[int] = []
        self.deleted_series: list[int] = []

    def library(self, endpoint: str):
        return self._series if endpoint == "/api/v3/series" else None

    def tags(self):
        return {}

    def episodes(self, sid: int):
        return self._eps.get(sid, [])

    def episode_files(self, sid: int):
        return self._efiles.get(sid, [])

    def series_import_history(self, sid: int):
        return self._hist.get(sid, [])

    def unmonitor_season(self, sid: int, snum: int) -> bool:
        self.unmonitored.append((sid, snum))
        return self.unmonitor_ok

    def delete_episode_file(self, fid: int) -> bool:
        self.deleted_files.append(fid)
        return True

    def delete_series(self, sid: int, *, delete_files: bool = True) -> bool:
        self.deleted_series.append(sid)
        return True


class _FakeJellyfin:
    def __init__(
        self,
        *,
        users: list[dict] | None = None,
        series_items: list[dict] | None = None,
        watch_items: dict[str, list[dict]] | None = None,
        sessions: list[dict] | None = None,
    ) -> None:
        self.configured = True
        self._users = users if users is not None else [{"Id": "u1", "Name": "alice"}]
        self._series = series_items if series_items is not None else []
        self._watch = watch_items or {}
        self._sessions = sessions if sessions is not None else []
        self.refreshed = 0

    def users(self):
        return self._users

    def items(self, item_types: str = "Movie,Series"):
        return self._series

    def user_watch_items(self, uid: str):
        return self._watch.get(uid, [])

    def sessions(self):
        return self._sessions

    def trigger_refresh(self) -> bool:
        self.refreshed += 1
        return True


def _opt_in_settings(media: Path, **overrides) -> SyncSettings:
    base = dict(
        media_dir=str(media),
        data_dir=str(media),
        require_separate_device=False,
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
        storage_stage3_trigger_pct=95.0,
        storage_stage3_target_pct=92.0,
        auto_retention_allowed_roots=(str(media),),
    )
    base.update(overrides)
    return SyncSettings(**base)


class TestP0UnmonitorSeason(unittest.TestCase):
    def test_unmonitor_season_failure_and_partial_season_delete_fail_closed(self) -> None:
        # 1. Season already unmonitored, but episode 101 still monitored -> MUST call PUT /episode/monitor; S02 untouched.
        state_eps = [
            {"id": 101, "seasonNumber": 1, "monitored": True},
            {"id": 201, "seasonNumber": 2, "monitored": True},
        ]
        state_seasons = [
            {"seasonNumber": 1, "monitored": False},
            {"seasonNumber": 2, "monitored": True},
        ]

        class _SonarrHttp:
            def __init__(self, *, fail_ep_put: bool = False, sticky_ep_monitored: bool = False) -> None:
                self.fail_ep_put = fail_ep_put
                self.sticky_ep_monitored = sticky_ep_monitored
                self.calls: list[tuple[str, str, object]] = []

            def request(self, method: str, url: str, data=None, **_kw):
                self.calls.append((method, url, data))
                if "/api/v3/episode/monitor" in url and method == "PUT":
                    if self.fail_ep_put:
                        return 500, None, "err"
                    if not self.sticky_ep_monitored:
                        ids = set((data or {}).get("episodeIds") or [])
                        for ep in state_eps:
                            if ep["id"] in ids:
                                ep["monitored"] = bool((data or {}).get("monitored", False))
                    return 200, [], None
                if "/api/v3/episode?" in url:
                    return 200, [dict(ep) for ep in state_eps], None
                if "/api/v3/series/5" in url:
                    if method == "PUT" and isinstance(data, dict):
                        state_seasons[:] = [dict(sn) for sn in data.get("seasons") or []]
                        return 200, {"id": 5, "seasons": list(state_seasons)}, None
                    return 200, {"id": 5, "seasons": [dict(sn) for sn in state_seasons]}, None
                return 200, {}, None

        # Reject bool and negative season numbers without HTTP calls
        h_bad = _SonarrHttp()
        c_bad = ArrApiClient("http://127.0.0.1:8989", "k", service="sonarr", http=h_bad)
        self.assertFalse(c_bad.unmonitor_season(5, True))  # type: ignore[arg-type]
        self.assertFalse(c_bad.unmonitor_season(5, -1))
        self.assertEqual(h_bad.calls, [])

        # PUT episode/monitor failure -> False
        h_fail = _SonarrHttp(fail_ep_put=True)
        self.assertFalse(ArrApiClient("http://127.0.0.1:8989", "k", service="sonarr", http=h_fail).unmonitor_season(5, 1))
        self.assertTrue(state_eps[0]["monitored"])

        # Sticky monitored=True on readback (partial success) -> False
        h_sticky = _SonarrHttp(sticky_ep_monitored=True)
        self.assertFalse(ArrApiClient("http://127.0.0.1:8989", "k", service="sonarr", http=h_sticky).unmonitor_season(5, 1))

        # Happy path: episode 101 unmonitored, episode 201 and season 2 untouched
        h_ok = _SonarrHttp()
        self.assertTrue(ArrApiClient("http://127.0.0.1:8989", "k", service="sonarr", http=h_ok).unmonitor_season(5, 1))
        ep_puts = [d for m, u, d in h_ok.calls if m == "PUT" and "/api/v3/episode/monitor" in u]
        self.assertEqual(ep_puts, [{"episodeIds": [101], "monitored": False}])
        self.assertFalse(state_eps[0]["monitored"])
        self.assertTrue(state_eps[1]["monitored"])
        self.assertTrue(state_seasons[1]["monitored"])

        # In run_auto_retention_task: unmonitor_season() -> False aborts BEFORE delete_episode_file()
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            f1 = media / "s1e1.mkv"
            f2 = media / "s2e1.mkv"
            f1.write_bytes(b"x")
            f2.write_bytes(b"y")
            series = [{"id": 10, "title": "Show", "tvdbId": 777, "path": str(media), "tags": [],
                       "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}]}]
            eps = {10: [{"id": 101, "seasonNumber": 1, "episodeFileId": 1001}, {"id": 201, "seasonNumber": 2, "episodeFileId": 2001}]}
            efiles = {10: [
                {"id": 1001, "seasonNumber": 1, "path": str(f1), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
                {"id": 2001, "seasonNumber": 2, "path": str(f2), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
            ]}
            son = _FakeSonarr(series, eps, efiles, unmonitor_ok=False)
            journal: list[dict] = []
            gs: dict = {}
            res = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(),
                guard=_FakeGuard(), settings=_opt_in_settings(media), seerr_requests=[],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state=gs, journal=journal, apply_actions=True,
                now_dt=datetime.datetime(2026, 4, 1, tzinfo=UTC), now_ts=1000.0,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["deleted"], [])
            self.assertEqual(son.deleted_files, [])
            self.assertEqual(journal[0]["status"], "failed")
            self.assertIn("season:10:1", gs["failed_cooldowns"])


class TestP0SeerrTypeAndSeasonMatching(unittest.TestCase):
    def test_movie_delete_ignores_same_tmdb_tv_record(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            mf = media / "film.mkv"
            mf.write_bytes(b"m")
            movies = [{"id": 1, "title": "Shared Id Film", "tmdbId": 42, "hasFile": True, "path": str(media), "tags": [],
                       "movieFile": {"path": str(mf), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"}}]
            seerr = _FakeSeerr(configured=True)
            res = run_auto_retention_task(
                radarr=_FakeRadarr(movies), sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=seerr, sab=_FakeSab(),
                guard=_FakeGuard(), settings=_opt_in_settings(media),
                seerr_requests=[
                    {"id": 10, "type": "movie", "status": 2, "media": {"id": 101, "tmdbId": 42, "status": 5}},
                    {"id": 20, "type": "tv", "status": 2, "media": {"id": 202, "tmdbId": 42}, "seasons": [{"seasonNumber": 1}]},
                ],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True,
                now_dt=datetime.datetime(2026, 4, 1, tzinfo=UTC), now_ts=1000.0,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(seerr.deleted_media, [101])

    def test_storage_guardian_season_tvdb_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            f1 = media / "s1.mkv"
            f2 = media / "s2.mkv"
            f1.write_bytes(b"1")
            f2.write_bytes(b"2")
            series = [{"id": 10, "title": "Show", "tvdbId": 777, "path": str(media), "tags": [],
                       "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}]}]
            eps = {10: [{"id": 1, "seasonNumber": 1, "episodeFileId": 101}, {"id": 2, "seasonNumber": 2, "episodeFileId": 102}]}
            efiles = {10: [
                {"id": 101, "seasonNumber": 1, "path": str(f1), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
                {"id": 102, "seasonNumber": 2, "path": str(f2), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
            ]}
            seerr = _FakeSeerr(configured=True)
            res = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=seerr, sab=_FakeSab(),
                guard=_FakeGuard(), settings=_opt_in_settings(media),
                seerr_requests=[
                    {"id": 91, "type": "tv", "status": 2, "media": {"id": 901, "tvdbId": 888, "status": 5}, "seasons": [{"seasonNumber": 1}]},
                    {"id": 92, "type": "tv", "status": 2, "media": {"id": 902, "tvdbId": 777, "status": 5}, "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}]},
                    {"id": 93, "type": "tv", "status": 2, "media": {"id": 903, "tvdbId": 777, "status": 5}, "seasons": [{"seasonNumber": 1}]},
                ],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True,
                now_dt=datetime.datetime(2026, 4, 1, tzinfo=UTC), now_ts=1000.0,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(seerr.deleted_reqs, [93])

    def test_deletion_sync_filters_seerr_by_type_and_valid_seasons(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            rad = mock.Mock(configured=True)
            rad.library.return_value = [{"id": 1, "title": "Gone Movie", "tmdbId": 42, "hasFile": True, "path": str(media / "missing_film"), "tags": []}]
            rad.tags.return_value = {}
            seerr = _FakeSeerr(configured=True)
            res = run_deletion_sync_task(
                radarr=rad,
                sonarr=mock.Mock(configured=False),
                media_dir=str(media),
                protected_tags=frozenset(),
                active_terms=set(),
                retention_delete_enabled=True,
                mount_ok=True,
                apply_actions=False,
                seerr=seerr,
                seerr_requests=[
                    {"id": 10, "type": "movie", "media": {"tmdbId": 42}},
                    {"id": 20, "type": "tv", "media": {"tmdbId": 42}, "seasons": [{"seasonNumber": 1}]},
                    {"id": 30, "type": "movie", "media": {"tmdbId": 42}},
                ],
                sync_seerr_requests=True,
                missing_tracker=None,
            )
            self.assertEqual([p["request_id"] for p in res["request_proposals"]], [10, 30])

            # Malformed TV seasonNumber is skipped
            son = mock.Mock(configured=True)
            son.library.return_value = [{"id": 2, "title": "Gone Show", "tvdbId": 99, "statistics": {"episodeFileCount": 2}, "path": str(media / "missing_show"), "tags": []}]
            son.tags.return_value = {}
            res_tv = run_deletion_sync_task(
                radarr=mock.Mock(configured=False),
                sonarr=son,
                media_dir=str(media),
                protected_tags=frozenset(),
                active_terms=set(),
                retention_delete_enabled=True,
                mount_ok=True,
                apply_actions=False,
                seerr=seerr,
                seerr_requests=[
                    {"id": 40, "type": "tv", "media": {"tvdbId": 99}, "seasons": [{"seasonNumber": None}]},
                    {"id": 41, "type": "tv", "media": {"tvdbId": 99}, "seasons": [{"seasonNumber": True}]},
                    {"id": 42, "type": "tv", "media": {"tvdbId": 99}, "seasons": [{"seasonNumber": 1}]},
                ],
                sync_seerr_requests=True,
                missing_tracker=None,
            )
            self.assertEqual([p["request_id"] for p in res_tv["request_proposals"]], [42])


class TestP0FailClosedValidationAndPagination(unittest.TestCase):
    def test_season_number_null_and_unresolved_favorite_parent_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            f1 = media / "s1.mkv"
            f1.write_bytes(b"1")
            series = [{"id": 10, "title": "Show", "tvdbId": 777, "path": str(media), "tags": [],
                       "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}]}]
            eps = {10: [{"id": 1, "seasonNumber": 1, "episodeFileId": 101}]}
            efiles = {10: [{"id": 101, "seasonNumber": 1, "path": str(f1), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"}]}
            s = _opt_in_settings(media)
            now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)

            # 1. Seerr seasonNumber null / bool blocks even at Stage 3 (97%)
            for bad_sn in (None, True, "bad"):
                r_sn = run_auto_retention_task(
                    radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles), jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                    settings=s,
                    seerr_requests=[{"id": 1, "type": "tv", "status": 2, "media": {"tvdbId": 777}, "seasons": [{"seasonNumber": bad_sn}]}],
                    total_bytes=100, used_bytes=97, active_terms=set(), guardian_state={}, apply_actions=True,
                    now_dt=now_dt, now_ts=1000.0,
                )
                self.assertTrue(r_sn["blocked"])
                self.assertEqual(r_sn["reason"], "seerr_request_season_malformed")
                self.assertEqual(r_sn["deleted"], [])

            # 2. Sonarr seasons[] entry with seasonNumber: null or True skips series (0 deletions)
            for bad_sn in (None, True):
                s_bad = [{**series[0], "seasons": [{"seasonNumber": bad_sn, "monitored": True}, {"seasonNumber": 1, "monitored": True}]}]
                r_sbad = run_auto_retention_task(
                    radarr=_FakeRadarr([]), sonarr=_FakeSonarr(s_bad, eps, efiles), jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                    settings=s, seerr_requests=[], total_bytes=100, used_bytes=97, active_terms=set(),
                    guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                )
                self.assertEqual(r_sbad["deleted"], [])

            # 3. Favorited Episode with SeriesName present but NO pkeys MUST NOT use title-only fallback
            jf_title_only = _FakeJellyfin(watch_items={
                "u1": [{"Type": "Episode", "SeriesId": "unknown", "SeriesName": "Show", "ParentIndexNumber": 1, "UserData": {"IsFavorite": True}}]
            })
            r_fav = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles), jellyfin=jf_title_only,
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=97, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_fav["blocked"])
            self.assertEqual(r_fav["reason"], "favorite_parent_unresolved")

            # 4. Watched Episode with ParentIndexNumber None or True fails closed
            for bad_pi in (None, True):
                jf_pi = _FakeJellyfin(
                    series_items=[{"Id": "jf-10", "Type": "Series", "ProviderIds": {"Tvdb": "777"}}],
                    watch_items={"u1": [{"Type": "Episode", "SeriesId": "jf-10", "ParentIndexNumber": bad_pi, "UserData": {"Played": True}}]},
                )
                r_pi = run_auto_retention_task(
                    radarr=_FakeRadarr([]), sonarr=_FakeSonarr(series, eps, efiles), jellyfin=jf_pi,
                    maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                    settings=s, seerr_requests=[], total_bytes=100, used_bytes=97, active_terms=set(),
                    guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                )
                self.assertTrue(r_pi["blocked"])
                self.assertEqual(r_pi["reason"], "season_number_invalid")

            # 5. Missing UserData on Jellyfin Movie fails closed
            jf_noud = _FakeJellyfin(watch_items={"u1": [{"Type": "Movie", "Id": "m1", "ProviderIds": {"Tmdb": "1"}}]})
            _w, w_err = _read_watch_state(jf_noud, frozenset())
            self.assertIsNone(_w)
            self.assertEqual(w_err, "jellyfin_userdata_missing")

            # 6. Maintainerr Guard sets watch_missing=True (partial_outage) on unresolved favorite parent even with SeriesName
            class _MaintStub:
                configured = True

                def execution_status(self):
                    return {"processingQueue": False}

                def exclusions(self):
                    return []

            jf_mg = _FakeJellyfin(watch_items={
                "u1": [{"Type": "Episode", "SeriesId": "unknown", "SeriesName": "Show", "UserData": {"IsFavorite": True}}]
            })
            mg_res = run_maintainerr_guard_task(
                maintainerr=_MaintStub(), radarr=mock.Mock(configured=False), sonarr=mock.Mock(configured=False),
                protected_tags=frozenset(), apply_actions=False, jellyfin=jf_mg,
            )
            self.assertTrue(mg_res["partial_outage"])
            self.assertFalse(mg_res["ok"])
            self.assertIn("jellyfin_watch_or_favorites_unavailable", mg_res["errors"])

            class _JfAllFavsUnresolved:
                configured = True

                def users(self):
                    return [{"Id": "u1", "Name": "alice"}]

                def user_all_favorites(self, _uid):
                    return [{"Type": "Episode", "SeriesId": "missing", "SeriesName": "Show"}]

            mg_af = run_maintainerr_guard_task(
                maintainerr=_MaintStub(), radarr=mock.Mock(configured=False), sonarr=mock.Mock(configured=False),
                protected_tags=frozenset(), apply_actions=False, jellyfin=_JfAllFavsUnresolved(),
            )
            self.assertTrue(mg_af["partial_outage"])
            self.assertFalse(mg_af["ok"])

            class _JfEpFavsUnresolved:
                configured = True

                def users(self):
                    return [{"Id": "u1", "Name": "alice"}]

                def user_episode_favorites(self, _uid):
                    return [{"Type": "Episode", "SeriesId": "missing", "SeriesName": "Show"}]

            mg_ef = run_maintainerr_guard_task(
                maintainerr=_MaintStub(), radarr=mock.Mock(configured=False), sonarr=mock.Mock(configured=False),
                protected_tags=frozenset(), apply_actions=False, jellyfin=_JfEpFavsUnresolved(),
            )
            self.assertTrue(mg_ef["partial_outage"])
            self.assertFalse(mg_ef["ok"])

    def test_seerr_pagination_fail_closed_and_no_admin_fallback(self) -> None:
        calls: list[str] = []

        class _PageFailHttp:
            def __init__(self, fail_skip: str | None = "2") -> None:
                self.fail_skip = fail_skip

            def request(self, _method: str, url: str, **_kw):
                calls.append(url)
                if self.fail_skip and f"skip={self.fail_skip}" in url:
                    return 500, None, "boom"
                if "skip=0" in url:
                    return 200, {"pageInfo": {"results": 4}, "results": [{"id": 1}, {"id": 2}]}, None
                return 200, {"pageInfo": {"results": 4}, "results": [{"id": 3}, {"id": 4}]}, None

        # Page 2 error -> None (never partial 2-item list!)
        cli = RequestClient("http://127.0.0.1:5055", "k", http=_PageFailHttp(fail_skip="2"))
        self.assertIsNone(cli.all_requests_cached(page_size=2, max_pages=5))

        # Truncated by max_pages while total > collected -> None
        cli_trunc = RequestClient("http://127.0.0.1:5055", "k", http=_PageFailHttp(fail_skip=None))
        self.assertIsNone(cli_trunc.all_requests_cached(page_size=2, max_pages=1))

        # Stage 3 with Seerr unavailable or 0 active human users fails closed (0 deletions)
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            mf = media / "m.mkv"
            mf.write_bytes(b"m")
            movies = [{"id": 1, "title": "Film", "tmdbId": 42, "hasFile": True, "path": str(media), "tags": [],
                       "movieFile": {"path": str(mf), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"}}]
            s = _opt_in_settings(media)
            now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)
            r_seerr = run_auto_retention_task(
                radarr=_FakeRadarr(movies), sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(configured=True), sab=_FakeSab(),
                guard=_FakeGuard(), settings=s, seerr_requests=None,
                total_bytes=100, used_bytes=97, active_terms=set(), guardian_state={}, apply_actions=True,
                now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_seerr["blocked"])
            self.assertEqual(r_seerr["reason"], "seerr_requests_unavailable")

            jf_disabled = _FakeJellyfin(users=[{"Id": "u1", "Name": "svc", "Policy": {"IsDisabled": True}}])
            r_nouser = run_auto_retention_task(
                radarr=_FakeRadarr(movies), sonarr=_FakeSonarr([], {}, {}), jellyfin=jf_disabled,
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(),
                guard=_FakeGuard(), settings=s, seerr_requests=[],
                total_bytes=100, used_bytes=97, active_terms=set(), guardian_state={}, apply_actions=True,
                now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_nouser["blocked"])
            self.assertEqual(r_nouser["reason"], "no_active_human_users")

    def test_stage3_optional_favorite_deletion_keeps_active_streams(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            mf = media / "fav.mkv"
            mf.write_bytes(b"m")
            movies = [{"id": 1, "title": "Fav Film", "tmdbId": 42, "hasFile": True, "path": str(media), "tags": [],
                       "movieFile": {"path": str(mf), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"}}]
            jf = _FakeJellyfin(
                watch_items={"u1": [{"Type": "Movie", "Id": "jf-1", "ProviderIds": {"Tmdb": "42"}, "UserData": {"IsFavorite": True}}]},
                sessions=[{"NowPlayingItem": {"Id": "jf-1", "Name": "Fav Film", "ProviderIds": {"Tmdb": "42"}}}],
            )
            rad = _FakeRadarr(movies)
            res = run_auto_retention_task(
                radarr=rad, sonarr=_FakeSonarr([], {}, {}), jellyfin=jf,
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                settings=_opt_in_settings(media, stage3_delete_favorites=True), seerr_requests=[],
                total_bytes=100, used_bytes=97, active_terms=set(), guardian_state={}, apply_actions=True,
                now_dt=datetime.datetime(2026, 4, 1, tzinfo=UTC), now_ts=1000.0,
            )
            self.assertEqual(rad.deleted, [])
            self.assertEqual(res["deleted"], [])
            self.assertEqual(res["stats"]["active_stream"], 1)

    def test_dry_run_state_unchanged_and_sab_pause_flag_checks_api_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            s = _opt_in_settings(media)
            now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)

            # pause() -> False MUST NOT set sab_paused_by_guardian
            gs: dict = {"emergency_stage": 0, "sab_paused_by_guardian": False}
            sab_fail = _FakeSab(pause_result=False, resume_result=None)
            # Include one configured Radarr returning empty library so guard runs Stage 3 exhausted path
            rad_empty = mock.Mock(configured=True)
            rad_empty.library.return_value = []
            rad_empty.tags.return_value = {}
            run_auto_retention_task(
                radarr=rad_empty, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=sab_fail, guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=97, active_terms=set(),
                guardian_state=gs, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertFalse(gs["sab_paused_by_guardian"])

            # resume() -> None MUST keep sab_paused_by_guardian=True
            gs_paused = {"emergency_stage": 3, "sab_paused_by_guardian": True}
            run_auto_retention_task(
                radarr=rad_empty, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=sab_fail, guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=82, active_terms=set(),
                guardian_state=gs_paused, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(gs_paused["sab_paused_by_guardian"])


class TestP0JellyfinFieldsAndJitRevalidation(unittest.TestCase):
    def test_jellyfin_fields_and_two_pass_series_indexing(self) -> None:
        seen_urls: list[str] = []

        class _RecHttp:
            def request(self, _method: str, url: str, **_kw):
                seen_urls.append(url)
                return 200, {"Items": []}, None

        jf = JellyfinApiClient("http://127.0.0.1:8096", "k", http=_RecHttp())
        jf.items()
        jf.user_watch_items("u1")
        self.assertIn("MediaStreams", seen_urls[0])
        for field in ("UserData", "SeriesName", "ParentIndexNumber", "IndexNumber"):
            self.assertIn(field, seen_urls[1])

        # Episode appears BEFORE its parent Series -> two-pass still resolves pkeys & protects series
        jf_rev = _FakeJellyfin(watch_items={
            "u1": [
                {"Type": "Episode", "Id": "ep1", "SeriesId": "ser1", "ParentIndexNumber": 1, "UserData": {"IsFavorite": True}},
                {"Type": "Series", "Id": "ser1", "Name": "Late Series", "ProviderIds": {"Tvdb": "555"}, "UserData": {"IsFavorite": False}},
            ]
        })
        watch, err = _read_watch_state(jf_rev, frozenset())
        self.assertEqual(err, "")
        assert watch is not None
        self.assertIn("provider:tvdb:555", watch["fav_keys"])

    def test_jit_refreshes_active_terms_and_seerr_requests_before_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            mf = media / "film.mkv"
            mf.write_bytes(b"m")
            movies = [{"id": 1, "title": "Target Film", "tmdbId": 42, "hasFile": True, "path": str(media), "tags": [],
                       "movieFile": {"path": str(mf), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"}}]
            now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)
            s = _opt_in_settings(media)

            # New active download appears during JIT recheck -> blocks deletion!
            rad1 = _FakeRadarr(movies)
            r1 = run_auto_retention_task(
                radarr=rad1, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                refresh_active_terms_fn=lambda: {"Target.Film.2025.1080p"},
            )
            self.assertEqual(rad1.deleted, [])
            self.assertTrue(any("policy_drifted_before_delete" in e for e in r1["errors"]))

            # Active queue refresh failure -> fails closed!
            rad2 = _FakeRadarr(movies)
            r2 = run_auto_retention_task(
                radarr=rad2, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                refresh_active_terms_fn=lambda: None,
            )
            self.assertEqual(rad2.deleted, [])
            self.assertEqual(r2["reason"], "jit_recheck_failed:active_queue_unavailable")

            # Seerr refresh failure during JIT recheck -> fails closed!
            rad3 = _FakeRadarr(movies)
            r3 = run_auto_retention_task(
                radarr=rad3, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(configured=True), sab=_FakeSab(), guard=_FakeGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                refresh_seerr_requests_fn=lambda: None,
            )
            self.assertEqual(rad3.deleted, [])
            self.assertEqual(r3["reason"], "jit_recheck_failed:seerr_requests_unavailable")

    def test_mount_canary_lost_during_final_http_recheck_aborts_before_journal_and_delete(self) -> None:
        now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)

        def _setup(td: str):
            media = Path(td)
            canary = media / ".mount_ok"
            canary.write_text("ok\n", encoding="utf-8")
            mf = media / "film.mkv"
            mf.write_bytes(b"m")
            movies = [{
                "id": 1, "title": "Target Film", "tmdbId": 42, "hasFile": True,
                "path": str(media), "tags": [],
                "movieFile": {"path": str(mf), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
            }]
            guard = StorageGuard(
                data_dir=str(media), media_dir=str(media),
                canary_name=".mount_ok", require_separate_device=False,
            )
            s = _opt_in_settings(media)
            return media, canary, movies, guard, s

        # 1) .mount_ok disappears during refresh_active_terms_fn -> 0 journal, 0 delete, 0 probe on missing mount
        with tempfile.TemporaryDirectory() as td:
            _media, canary, movies, guard, s = _setup(td)
            probe_calls = 0
            orig_probe = guard.jit_write_probe

            def _counted_probe():
                nonlocal probe_calls
                probe_calls += 1
                return orig_probe()

            rad = _FakeRadarr(movies)
            journal: list[dict] = []
            with mock.patch.object(guard, "jit_write_probe", side_effect=_counted_probe):
                res = run_auto_retention_task(
                    radarr=rad, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=guard,
                    settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                    guardian_state={}, journal=journal, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                    refresh_active_terms_fn=lambda: (canary.unlink(), set())[1],
                )
            self.assertTrue(res["blocked"])
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "jit_guard_failed_before_delete")
            self.assertEqual(res["deleted"], [])
            self.assertEqual(rad.deleted, [])
            self.assertEqual(journal, [])
            self.assertEqual(probe_calls, 1)

        # 2) .mount_ok disappears during refresh_seerr_requests_fn -> 0 journal, 0 delete
        with tempfile.TemporaryDirectory() as td:
            _media, canary, movies, guard, s = _setup(td)
            rad = _FakeRadarr(movies)
            journal = []
            res = run_auto_retention_task(
                radarr=rad, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(configured=True), sab=_FakeSab(), guard=guard,
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, journal=journal, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                refresh_seerr_requests_fn=lambda: (canary.unlink(), [])[1],
            )
            self.assertTrue(res["blocked"])
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "jit_guard_failed_before_delete")
            self.assertEqual(res["deleted"], [])
            self.assertEqual(rad.deleted, [])
            self.assertEqual(journal, [])

        # 3) .mount_ok disappears during final _collect_candidates radarr.library() HTTP recheck
        with tempfile.TemporaryDirectory() as td:
            _media, canary, movies, guard, s = _setup(td)

            class _DropCanaryOnSecondLib(_FakeRadarr):
                def __init__(self, m):
                    super().__init__(m)
                    self.lib_calls = 0

                def library(self, endpoint: str):
                    self.lib_calls += 1
                    if self.lib_calls == 2 and canary.exists():
                        canary.unlink()
                    return super().library(endpoint)

            rad = _DropCanaryOnSecondLib(movies)
            journal = []
            res = run_auto_retention_task(
                radarr=rad, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=guard,
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, journal=journal, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(res["blocked"])
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "jit_guard_failed_before_delete")
            self.assertEqual(res["deleted"], [])
            self.assertEqual(rad.deleted, [])
            self.assertEqual(journal, [])

        # 4) .mount_ok disappears during persist_state_fn() after journal append -> 0 delete, accurate journal status
        with tempfile.TemporaryDirectory() as td:
            _media, canary, movies, guard, s = _setup(td)
            rad = _FakeRadarr(movies)
            journal = []
            p_calls = 0

            def _persist():
                nonlocal p_calls
                p_calls += 1
                if p_calls == 1 and canary.exists():
                    canary.unlink()
                return True

            res = run_auto_retention_task(
                radarr=rad, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=guard,
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, journal=journal, persist_state_fn=_persist,
                apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(res["blocked"])
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "jit_guard_failed_before_delete")
            self.assertEqual(res["deleted"], [])
            self.assertEqual(rad.deleted, [])
            self.assertEqual(len(journal), 1)
            self.assertEqual(journal[0]["status"], "aborted_mount_guard")

        # 5) Season multi-file delete: .mount_ok vanishes between epfile 1 and 2 -> stops before epfile 2
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            canary = media / ".mount_ok"
            canary.write_text("ok\n", encoding="utf-8")
            sdir = media / "Show"
            sdir.mkdir()
            f1 = sdir / "ep1.mkv"
            f2 = sdir / "ep2.mkv"
            f1.write_bytes(b"a")
            f2.write_bytes(b"b")
            series = [{"id": 50, "title": "Multi Ep Show", "tmdbId": 500, "tvdbId": 5000, "path": str(sdir), "tags": []}]
            eps = {
                50: [
                    {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "episodeFileId": 101, "monitored": True},
                    {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "hasFile": True, "episodeFileId": 102, "monitored": True},
                    {"id": 3, "seasonNumber": 2, "episodeNumber": 1, "hasFile": True, "episodeFileId": 201, "monitored": True},
                ]
            }
            efiles = {
                50: [
                    {"id": 101, "seasonNumber": 1, "path": str(f1), "size": 50, "dateAdded": "2025-01-01T00:00:00Z"},
                    {"id": 102, "seasonNumber": 1, "path": str(f2), "size": 50, "dateAdded": "2025-01-01T00:00:00Z"},
                    {"id": 201, "seasonNumber": 2, "path": str(sdir / "s2.mkv"), "size": 50, "dateAdded": "2026-03-20T00:00:00Z"},
                ]
            }

            class _DropCanaryAfterFirstEp(_FakeSonarr):
                def delete_episode_file(self, fid: int) -> bool:
                    ok = super().delete_episode_file(fid)
                    if fid == 101 and canary.exists():
                        canary.unlink()
                    return ok

            guard = StorageGuard(
                data_dir=str(media), media_dir=str(media),
                canary_name=".mount_ok", require_separate_device=False,
            )
            son = _DropCanaryAfterFirstEp(series, eps, efiles)
            journal = []
            res = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=guard,
                settings=_opt_in_settings(media), seerr_requests=[], total_bytes=100, used_bytes=85,
                active_terms=set(), guardian_state={}, journal=journal,
                apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(res["blocked"])
            self.assertTrue(res["partial_failure"])
            self.assertEqual(res["reason"], "jit_guard_failed_before_delete")
            self.assertEqual(son.deleted_files, [101])
            self.assertEqual(res["deleted"], [])
            self.assertEqual(journal[0]["status"], "partial_failure")

        # 6) Season delete: .mount_ok vanishes during unmonitor_season() -> 0 epfile deletes, aborted_mount_guard
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            canary = media / ".mount_ok"
            canary.write_text("ok\n", encoding="utf-8")
            sdir = media / "Show"
            sdir.mkdir()
            f1 = sdir / "ep1.mkv"
            f1.write_bytes(b"a")
            series = [{"id": 50, "title": "Unmon Drop Show", "tmdbId": 501, "tvdbId": 5001, "path": str(sdir), "tags": []}]
            eps = {
                50: [
                    {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "episodeFileId": 101, "monitored": True},
                    {"id": 2, "seasonNumber": 2, "episodeNumber": 1, "hasFile": True, "episodeFileId": 201, "monitored": True},
                ]
            }
            efiles = {
                50: [
                    {"id": 101, "seasonNumber": 1, "path": str(f1), "size": 50, "dateAdded": "2025-01-01T00:00:00Z"},
                    {"id": 201, "seasonNumber": 2, "path": str(sdir / "s2.mkv"), "size": 50, "dateAdded": "2026-03-20T00:00:00Z"},
                ]
            }

            class _DropCanaryOnUnmonitor(_FakeSonarr):
                def unmonitor_season(self, sid: int, snum: int) -> bool:
                    ok = super().unmonitor_season(sid, snum)
                    if canary.exists():
                        canary.unlink()
                    return ok

            guard = StorageGuard(
                data_dir=str(media), media_dir=str(media),
                canary_name=".mount_ok", require_separate_device=False,
            )
            son = _DropCanaryOnUnmonitor(series, eps, efiles)
            journal = []
            res = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=guard,
                settings=_opt_in_settings(media), seerr_requests=[], total_bytes=100, used_bytes=85,
                active_terms=set(), guardian_state={}, journal=journal,
                apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(res["blocked"])
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "jit_guard_failed_before_delete")
            self.assertEqual(son.deleted_files, [])
            self.assertEqual(journal[0]["status"], "aborted_mount_guard")

        # 7) .mount_ok disappears during refresh_active_terms_fn AND candidate drifts -> still blocks before SAB pause
        with tempfile.TemporaryDirectory() as td:
            _media, canary, movies, guard, s = _setup(td)
            rad = _FakeRadarr(movies)
            sab = _FakeSab()
            journal = []
            res = run_auto_retention_task(
                radarr=rad, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=sab, guard=guard,
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=97, active_terms=set(),
                guardian_state={}, journal=journal, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                refresh_active_terms_fn=lambda: (canary.unlink(), {"Target.Film"})[1],
            )
            self.assertTrue(res["blocked"])
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "jit_guard_failed_before_delete")
            self.assertEqual(sab.paused, 0)
            self.assertEqual(rad.deleted, [])
            self.assertEqual(journal, [])

        # 8) Positive control: .mount_ok intact throughout -> legitimate deletion succeeds and journals
        with tempfile.TemporaryDirectory() as td:
            _media, _canary, movies, guard, s = _setup(td)
            rad = _FakeRadarr(movies)
            journal = []
            res = run_auto_retention_task(
                radarr=rad, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(), sab=_FakeSab(), guard=guard,
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, journal=journal, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                refresh_active_terms_fn=set,
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["blocked"])
            self.assertEqual(rad.deleted, [1])
            self.assertEqual(len(res["deleted"]), 1)
            self.assertEqual(len(journal), 1)
            self.assertEqual(journal[0]["status"], "deleted")


class TestP0SabDynamicThrottling(unittest.TestCase):
    def test_lan_direct_play_stays_unlimited_while_remote_throttles_and_respects_cooldown(self) -> None:
        self.assertFalse(_is_local_ip(""))
        self.assertFalse(_is_local_ip("100.64.0.5"))
        self.assertFalse(_is_local_ip("100.100.100.100"))
        self.assertFalse(_is_local_ip("::ffff:100.64.0.5"))
        self.assertTrue(_is_local_ip("::ffff:192.168.1.10"))

        s = SyncSettings(sab_throttle_enabled=True, sab_throttle_cooldown_sec=60.0)
        sess_local = classify_jellyfin_sessions([{"RemoteEndPoint": "192.168.1.10", "NowPlayingItem": {"Id": "1"}}])
        sess_remote = classify_jellyfin_sessions([{"RemoteEndPoint": "100.64.0.5", "NowPlayingItem": {"Id": "1"}}])
        self.assertFalse(sess_local.remote_active)
        self.assertTrue(sess_remote.remote_active)

        idle = plan_throttle_tier(TIER_UNLIMITED, sess_local, 10.0, 0.0, s)
        self.assertEqual(idle.tier, TIER_UNLIMITED)
        self.assertEqual(idle.limit, "0")

        self.assertEqual(plan_throttle_tier(TIER_UNLIMITED, sess_remote, 10.0, 0.0, s).tier, TIER_MODERATE)
        self.assertEqual(
            plan_throttle_tier(TIER_MODERATE, sess_local, 10.0, 0.0, s, cooldown_elapsed=False).tier,
            TIER_MODERATE,
        )
        self.assertEqual(
            plan_throttle_tier(TIER_MODERATE, sess_local, 10.0, 0.0, s, cooldown_elapsed=True).limit,
            "0",
        )

        # set_speedlimit normalization & validation
        sent: list[str] = []

        class _SabHttp:
            def request(self, _m, url, **_kw):
                sent.append(url)
                return 200, {"status": True}, None

        sab = DownloaderClient("http://127.0.0.1:8080", "k", http=_SabHttp())
        self.assertTrue(sab.set_speedlimit(""))
        self.assertTrue(sab.set_speedlimit("unlimited"))
        self.assertTrue(sab.set_speedlimit(False))  # type: ignore[arg-type]
        self.assertTrue(sab.set_speedlimit("25M"))
        with self.assertRaises(ValueError):
            sab.set_speedlimit("10M;evil")
        self.assertIn("value=0", sent[0])
        self.assertIn("value=0", sent[1])
        self.assertIn("value=0", sent[2])
        self.assertIn("value=25M", sent[3])

    def test_video_transcode_triggers_heavy_limit_but_audio_directstream_does_not(self) -> None:
        # Paused session is ignored completely
        paused = classify_jellyfin_sessions([{
            "RemoteEndPoint": "198.51.100.5",
            "NowPlayingItem": {"Id": "1"},
            "PlayState": {"IsPaused": True, "PlayMethod": "Transcode"},
            "TranscodingInfo": {"IsVideoDirect": False},
        }])
        self.assertFalse(paused.any_active)
        self.assertFalse(paused.video_transcode)

        # PlayMethod=Transcode with no IsVideoDirect=True -> video transcode
        tc_pm = classify_jellyfin_sessions([{
            "RemoteEndPoint": "127.0.0.1",
            "NowPlayingItem": {"Id": "1"},
            "PlayState": {"PlayMethod": "Transcode"},
        }])
        self.assertTrue(tc_pm.video_transcode)

        # Audio-only transcode / Video DirectStream -> NOT video_transcode
        audio_ds = classify_jellyfin_sessions([{
            "RemoteEndPoint": "127.0.0.1",
            "NowPlayingItem": {"Id": "1"},
            "PlayState": {"PlayMethod": "Transcode"},
            "TranscodingInfo": {"IsVideoDirect": True},
        }])
        self.assertTrue(audio_ds.any_active)
        self.assertFalse(audio_ds.video_transcode)

    def test_cpu_iowait_streak_and_hysteresis(self) -> None:
        s = SyncSettings(sab_throttle_enabled=True, throttle_cpu_high=80.0, throttle_cpu_low=60.0, throttle_iowait_low=12.0, throttle_iowait_high=25.0, throttle_iowait_critical=40.0)
        none_sess = classify_jellyfin_sessions([])
        self.assertEqual(plan_throttle_tier(TIER_UNLIMITED, none_sess, 85.0, 0.0, s, high_load_streak=1).tier, TIER_UNLIMITED)
        self.assertEqual(plan_throttle_tier(TIER_UNLIMITED, none_sess, 85.0, 0.0, s, high_load_streak=2).tier, TIER_MODERATE)
        # Step-down held while iowait >= throttle_iowait_low even with low CPU
        self.assertEqual(plan_throttle_tier(TIER_MODERATE, none_sess, 10.0, 15.0, s, cooldown_elapsed=True).tier, TIER_MODERATE)
        self.assertEqual(plan_throttle_tier(TIER_MODERATE, none_sess, 10.0, 5.0, s, cooldown_elapsed=True).limit, "0")

    def test_disabled_when_env_false_and_reconcile_startup_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / ".mount_ok").write_text("ok\n", encoding="utf-8")

            # Opt-out: 0 set_speedlimit calls & throttle is None
            s_off = SyncSettings(
                data_dir=str(d), media_dir=str(d), require_separate_device=False,
                state_file=str(d / "st.json"), heartbeat_file=str(d / "hb"),
                sabnzbd_url="http://127.0.0.1:8080", sabnzbd_key="k",
                dry_run=False, sab_throttle_enabled=False,
            )
            rt_off = media_sync.MediaSyncRuntime(s_off, apply=True)
            rt_off.sab = mock.Mock(configured=True, is_throttled=DownloaderClient.is_throttled)
            rt_off.sab.queue.return_value = {"slots": [], "speedlimit_abs": "15728640"}
            rt_off.sab.get_misc_config.return_value = {}
            out_off = rt_off.run_cycle()
            self.assertIsNone(out_off["throttle"])
            rt_off.sab.set_speedlimit.assert_not_called()

            # Jellyfin configured & unreachable (sessions=None) -> fail-safe, NEVER unthrottle!
            s_on = SyncSettings(
                data_dir=str(d), media_dir=str(d), require_separate_device=False,
                state_file=str(d / "st2.json"), heartbeat_file=str(d / "hb2"),
                jellyfin_url="http://127.0.0.1:8096", jellyfin_key="jk",
                sabnzbd_url="http://127.0.0.1:8080", sabnzbd_key="sk",
                dry_run=False, sab_throttle_enabled=True,
            )
            rt_jf_down = media_sync.MediaSyncRuntime(s_on, apply=True)
            rt_jf_down.jellyfin = mock.Mock(configured=True)
            rt_jf_down.jellyfin.sessions.return_value = None
            rt_jf_down.sab = mock.Mock(configured=True, is_throttled=DownloaderClient.is_throttled)
            rt_jf_down.sab.queue.return_value = {"slots": [], "speedlimit_abs": "15728640"}
            rt_jf_down.sab.get_misc_config.return_value = {}
            out_down = rt_jf_down.run_cycle()
            self.assertEqual(out_down["throttle"]["reason"], "fail_safe_unavailable")
            rt_jf_down.sab.set_speedlimit.assert_not_called()

            # Failed set_speedlimit leaves _throttle_tier unchanged; repeated success dedups writes
            rt_dedup = media_sync.MediaSyncRuntime(s_on, apply=True)
            rt_dedup.jellyfin = mock.Mock(configured=True)
            rt_dedup.jellyfin.sessions.return_value = [{"RemoteEndPoint": "100.64.0.5", "NowPlayingItem": {"Id": "1"}}]
            rt_dedup.sab = mock.Mock(configured=True, is_throttled=DownloaderClient.is_throttled)
            rt_dedup.sab.queue.return_value = {"slots": [{"nzo_id": "z1", "filename": "Test"}]}
            rt_dedup.sab.get_misc_config.return_value = {}
            rt_dedup.sab.set_speedlimit.return_value = False
            with mock.patch.object(media_sync, "compute_cpu_iowait", return_value=(10.0, 0.0)):
                rt_dedup.run_cycle()
                self.assertEqual(rt_dedup._throttle_tier, TIER_UNLIMITED)
                rt_dedup.sab.set_speedlimit.return_value = True
                rt_dedup.run_cycle()
                self.assertEqual(rt_dedup._throttle_tier, TIER_MODERATE)
                calls_after_first_ok = rt_dedup.sab.set_speedlimit.call_count
                rt_dedup.run_cycle()
                self.assertEqual(rt_dedup.sab.set_speedlimit.call_count, calls_after_first_ok)


class TestP0BaseStorageGuardAndDaemonLoop(unittest.TestCase):
    def test_verify_integrity_catches_oserror(self) -> None:
        g = StorageGuard(data_dir="/nonexistent-a", media_dir="/nonexistent-b", require_separate_device=False)
        for fn in ("os.path.isdir", "os.path.isfile", "os.stat"):
            with mock.patch(fn, side_effect=OSError("EIO")):
                ok, errs = g.verify_integrity()
                self.assertFalse(ok)
                self.assertTrue(errs)

    def test_missing_media_dir_without_scan_guard_blocks_all_mutations_and_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_d = root / "data"
            media_d = root / "media"
            hb = root / "hb"
            s = SyncSettings(
                data_dir=str(data_d), media_dir=str(media_d), require_separate_device=False,
                state_file=str(data_d / "state.json"), heartbeat_file=str(hb),
                radarr_url="http://127.0.0.1:7878", radarr_key="rk",
                dry_run=False, enable_scan_guard=False,
                enable_auto_import=True, enable_backlog_search=True, enable_deletion_sync=True,
                retention_delete_enabled=True, enable_auto_retention=True,
            )
            rt = media_sync.MediaSyncRuntime(s, apply=True)
            rt.radarr = mock.Mock(configured=True)
            rt.radarr.queue.return_value = []
            rt.radarr.library.return_value = []
            rt.radarr.tags.return_value = {}
            out = rt.run_cycle(force_all=True, now_epoch=1000.0)
            self.assertFalse(out["mount_ok"])
            self.assertTrue(out["retention"]["blocked"])
            self.assertEqual(out["tasks"], {"mount_guard": {"blocked": True, "reason": "mount_guard_failed"}})
            self.assertFalse(data_d.exists())
            self.assertFalse(media_d.exists())
            rt.radarr.post_command.assert_not_called()
            rt.radarr.delete_movie.assert_not_called()
            self.assertTrue(hb.is_file())

    def test_main_loop_runs_cycles_and_isolates_exception_with_redacted_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock_f = root / "ms.lock"
            hb_f = root / "hb"
            state_f = root / "state.json"
            env = {
                "DATA_ROOT": str(root),
                "MEDIA_DIR": str(root),
                "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "false",
                "MEDIA_SYNC_STATE_FILE": str(state_f),
                "MEDIA_SYNC_HEARTBEAT_FILE": str(hb_f),
                "RADARR_API_KEY": SYNTH_SECRET,
                "POLL_INTERVAL_ACTIVE": "0.01",
                "POLL_INTERVAL_IDLE": "0.01",
            }
            calls = [0]

            class _FakeEv:
                def __init__(self) -> None:
                    self._set = False

                def is_set(self) -> bool:
                    return self._set

                def wait(self, _sec: float) -> bool:
                    if calls[0] >= 2:
                        self._set = True
                    return self._set

                def set(self) -> None:
                    self._set = True

            orig_run = media_sync.MediaSyncRuntime.run_cycle

            def _flaky_run(self, *args, **kwargs):
                calls[0] += 1
                if calls[0] == 1:
                    raise RuntimeError(f"boom {SYNTH_SECRET} http://x?apikey={SYNTH_SECRET}")
                self.store.warnings.append(f"corrupt state {SYNTH_SECRET}")
                return orig_run(self, *args, **kwargs)

            with (
                mock.patch.dict("os.environ", env, clear=True),
                mock.patch.object(media_sync.threading, "Event", _FakeEv),
                mock.patch.object(media_sync.MediaSyncRuntime, "run_cycle", _flaky_run),
                self.assertLogs("media_sync", level="WARNING") as logs,
            ):
                rc = media_sync.main(["--lock-file", str(lock_f)])
            self.assertEqual(rc, 0)
            self.assertEqual(calls[0], 2)
            joined = "\n".join(logs.output)
            self.assertIn("Cycle failed (RuntimeError)", joined)
            self.assertIn("corrupt state", joined)
            self.assertNotIn(SYNTH_SECRET, joined)


class TestP0G2EG4BSeerrGuards(unittest.TestCase):
    def test_g2e_conflicting_stable_ids_block_retention_cleanup_and_deletion_sync(self) -> None:
        from toolkit.sync_media_ops import match_seerr_request_identity

        # Direct unit matrix on match_seerr_request_identity
        self.assertEqual(
            match_seerr_request_identity(
                {"type": "tv", "media": {"tmdbId": 99001, "tvdbId": 99999}},
                expected_type="tv", target_tmdb=99001, target_tvdb=88001,
            ),
            "conflict",
        )
        self.assertEqual(
            match_seerr_request_identity(
                {"type": "tv", "media": {"tmdbId": 12345, "tvdbId": 88001}},
                expected_type="tv", target_tmdb=99001, target_tvdb=88001,
            ),
            "conflict",
        )
        self.assertEqual(
            match_seerr_request_identity(
                {"id": 9, "type": "tv", "media": {"tmdbId": 99001}},
                expected_type="tv", target_tmdb=99001, target_tvdb=88001,
            ),
            "match",
        )
        self.assertEqual(
            match_seerr_request_identity(
                {"id": 9, "type": "tv", "media": {"tvdbId": 88001}},
                expected_type="tv", target_tmdb=99001, target_tvdb=88001,
            ),
            "match",
        )
        self.assertEqual(
            match_seerr_request_identity(
                {"type": "tv", "media": {"tmdbId": 99001, "tvdbId": 0}},
                expected_type="tv", target_tmdb=99001, target_tvdb=88001,
            ),
            "invalid",
        )
        self.assertEqual(
            match_seerr_request_identity(
                {"type": "tv", "media": {"tmdbId": 99001, "tvdbId": True}},
                expected_type="tv", target_tmdb=99001, target_tvdb=88001,
            ),
            "invalid",
        )
        self.assertEqual(
            match_seerr_request_identity(
                {"type": "tv", "media": {"tmdbId": 99001, "tvdbId": "bad"}},
                expected_type="tv", target_tmdb=99001, target_tvdb=88001,
            ),
            "invalid",
        )

        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            f1 = media / "s1.mkv"
            f2 = media / "s2.mkv"
            f1.write_bytes(b"1")
            f2.write_bytes(b"2")
            series = [{
                "id": 99, "title": "Conflict Show", "tmdbId": 99001, "tvdbId": 88001, "path": str(media), "tags": [],
                "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}],
            }]
            eps = {99: [
                {"id": 1, "seasonNumber": 1, "episodeFileId": 101},
                {"id": 2, "seasonNumber": 2, "episodeFileId": 102},
            ]}
            efiles = {99: [
                {"id": 101, "seasonNumber": 1, "path": str(f1), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
                {"id": 102, "seasonNumber": 2, "path": str(f2), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
            ]}
            now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)
            s = _opt_in_settings(media, stage3_delete_favorites=True)

            # Exact G2E repro: tmdb matches, tvdb contradicts -> 0 deletions, 0 Seerr deletes (Stage 1 & Stage 3!)
            for used_b in (85, 97):
                for bad_req in (
                    {"id": 9, "type": "tv", "status": 2, "media": {"id": 900, "tmdbId": 99001, "tvdbId": 99999, "status": 5}, "seasons": [{"seasonNumber": 1}]},
                    {"id": 10, "type": "tv", "status": 2, "media": {"id": 900, "tmdbId": 11111, "tvdbId": 88001, "status": 5}, "seasons": [{"seasonNumber": 1}]},
                    {"id": 11, "type": "tv", "status": 2, "media": {"id": 900, "tmdbId": 99001, "tvdbId": "bad", "status": 5}, "seasons": [{"seasonNumber": 1}]},
                ):
                    son = _FakeSonarr(series, eps, efiles)
                    seerr = _FakeSeerr(configured=True)
                    res = run_auto_retention_task(
                        radarr=_FakeRadarr([]), sonarr=son, jellyfin=_FakeJellyfin(),
                        maintainerr=_FakeMaint(), seerr=seerr, sab=_FakeSab(),
                        guard=_FakeGuard(), settings=s, seerr_requests=[bad_req],
                        total_bytes=100, used_bytes=used_b, active_terms=set(),
                        guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                    )
                    self.assertEqual(res["deleted"], [])
                    self.assertEqual(son.deleted_files, [])
                    self.assertEqual(seerr.deleted_reqs, [])
                    self.assertEqual(res["stats"]["seerr_id_conflict"], 1)

            # Conflict appearing only during JIT recheck aborts deletion
            son_jit = _FakeSonarr(series, eps, efiles)
            seerr_jit = _FakeSeerr(configured=True)
            r_jit = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son_jit, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=seerr_jit, sab=_FakeSab(),
                guard=_FakeGuard(), settings=s, seerr_requests=[],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                refresh_seerr_requests_fn=lambda: [
                    {"id": 9, "type": "tv", "status": 2, "media": {"id": 900, "tmdbId": 99001, "tvdbId": 99999, "status": 5}, "seasons": [{"seasonNumber": 1}]}
                ],
            )
            self.assertEqual(r_jit["deleted"], [])
            self.assertEqual(son_jit.deleted_files, [])
            self.assertEqual(seerr_jit.deleted_reqs, [])
            self.assertTrue(any("policy_drifted_before_delete" in e for e in r_jit["errors"]))

            # Positive control: optional tvdbId missing, unique tmdbId match, fulfilled -> allowed
            for opt_media in (
                {"id": 900, "tmdbId": 99001, "status": 5},
                {"id": 900, "tmdbId": 99001, "tvdbId": None, "status": 5},
                {"id": 900, "tmdbId": "", "tvdbId": 88001, "status": 5},
            ):
                son_ok = _FakeSonarr(series, eps, efiles)
                seerr_ok = _FakeSeerr(configured=True)
                r_ok = run_auto_retention_task(
                    radarr=_FakeRadarr([]), sonarr=son_ok, jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=seerr_ok, sab=_FakeSab(),
                    guard=_FakeGuard(), settings=s,
                    seerr_requests=[{"id": 9, "type": "tv", "status": 2, "media": opt_media, "seasons": [{"seasonNumber": 1}]}],
                    total_bytes=100, used_bytes=85, active_terms=set(),
                    guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                )
                self.assertTrue(r_ok["ok"])
                self.assertEqual(son_ok.deleted_files, [101])
                self.assertEqual(seerr_ok.deleted_reqs, [9])

            # deletion_sync: conflicting IDs fail closed (0 ARR deletes, 0 Seerr proposals)
            son_ds = mock.Mock(configured=True)
            son_ds.library.return_value = [{
                "id": 99, "title": "Gone Show", "tmdbId": 99001, "tvdbId": 88001,
                "statistics": {"episodeFileCount": 1}, "path": str(media / "missing_show"), "tags": [],
            }]
            son_ds.tags.return_value = {}
            seerr_ds = _FakeSeerr(configured=True)
            ds_conf = run_deletion_sync_task(
                radarr=mock.Mock(configured=False), sonarr=son_ds, media_dir=str(media),
                protected_tags=frozenset(), active_terms=set(), retention_delete_enabled=True,
                mount_ok=True, apply_actions=True, seerr=seerr_ds,
                seerr_requests=[{"id": 9, "type": "tv", "media": {"tmdbId": 99001, "tvdbId": 99999}, "seasons": [{"seasonNumber": 1}]}],
                sync_seerr_requests=True, missing_tracker=None,
            )
            self.assertFalse(ds_conf["ok"])
            self.assertTrue(ds_conf["blocked"])
            self.assertEqual(ds_conf["reason"], "seerr_id_conflict")
            self.assertEqual(ds_conf["request_proposals"], [])
            son_ds.delete_item.assert_not_called()
            self.assertEqual(seerr_ds.deleted_reqs, [])

            # deletion_sync positive control: missing optional tvdbId matches uniquely
            ds_ok = run_deletion_sync_task(
                radarr=mock.Mock(configured=False), sonarr=son_ds, media_dir=str(media),
                protected_tags=frozenset(), active_terms=set(), retention_delete_enabled=True,
                mount_ok=True, apply_actions=False, seerr=seerr_ds,
                seerr_requests=[{"id": 12, "type": "tv", "media": {"tmdbId": 99001}, "seasons": [{"seasonNumber": 1}]}],
                sync_seerr_requests=True, missing_tracker=None,
            )
            self.assertTrue(ds_ok["ok"])
            self.assertEqual([p["request_id"] for p in ds_ok["request_proposals"]], [12])

    def test_g4b_active_seerr_request_protects_movie_and_tv_season_initial_and_jit_stage3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            mf = media / "film.mkv"
            f1 = media / "s1.mkv"
            f2 = media / "s2.mkv"
            mf.write_bytes(b"m")
            f1.write_bytes(b"1")
            f2.write_bytes(b"2")
            movies = [{
                "id": 10, "title": "Film", "tmdbId": 99001, "hasFile": True, "path": str(media), "tags": [],
                "movieFile": {"path": str(mf), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
            }]
            series = [{
                "id": 99, "title": "Show", "tmdbId": 99001, "tvdbId": 88001, "path": str(media), "tags": [],
                "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}],
            }]
            eps = {99: [
                {"id": 1, "seasonNumber": 1, "episodeFileId": 101},
                {"id": 2, "seasonNumber": 2, "episodeFileId": 102},
            ]}
            efiles = {99: [
                {"id": 101, "seasonNumber": 1, "path": str(f1), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
                {"id": 102, "seasonNumber": 2, "path": str(f2), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
            ]}
            now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)
            s = _opt_in_settings(media, stage3_delete_favorites=True)

            # Exact G4B Movie JIT repro (Stage 1 & Stage 3!)
            for used_b in (85, 97):
                rad = _FakeRadarr(movies)
                seerr = _FakeSeerr(configured=True)
                r_m = run_auto_retention_task(
                    radarr=rad, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=seerr, sab=_FakeSab(),
                    guard=_FakeGuard(), settings=s, seerr_requests=[],
                    total_bytes=100, used_bytes=used_b, active_terms=set(),
                    guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                    refresh_seerr_requests_fn=lambda: [{"id": 1, "type": "movie", "status": 2, "media": {"id": 101, "tmdbId": 99001}}],
                )
                self.assertEqual(r_m["deleted"], [])
                self.assertEqual(rad.deleted, [])
                self.assertEqual(seerr.deleted_media, [])

            # Exact G4B TV JIT repro (Stage 1 & Stage 3!): S1 protected; S2 is NOT blanket-blocked
            for used_b in (85, 97):
                son = _FakeSonarr(series, eps, efiles)
                seerr = _FakeSeerr(configured=True)
                r_tv = run_auto_retention_task(
                    radarr=_FakeRadarr([]), sonarr=son, jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=seerr, sab=_FakeSab(),
                    guard=_FakeGuard(), settings=s, seerr_requests=[],
                    total_bytes=100, used_bytes=used_b, active_terms=set(),
                    guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                    refresh_seerr_requests_fn=lambda: [{
                        "id": 22, "type": "tv", "status": 2,
                        "media": {"id": 202, "tmdbId": 99001, "tvdbId": 88001},
                        "seasons": [{"seasonNumber": 1}],
                    }],
                )
                self.assertEqual(r_tv["deleted"], [])
                self.assertEqual(son.deleted_files, [])
                self.assertEqual(seerr.deleted_reqs, [])

            # Initial protection across PENDING(1) even if AVAILABLE(5), APPROVED(2) unfulfilled, FAILED(4), unknown/None/bool status
            for active_req in (
                {"id": 1, "type": "movie", "status": 1, "media": {"id": 101, "tmdbId": 99001, "status": 5}},
                {"id": 2, "type": "movie", "status": 2, "media": {"id": 101, "tmdbId": 99001, "status": 3}},
                {"id": 3, "type": "movie", "status": 4, "media": {"id": 101, "tmdbId": 99001}},
                {"id": 4, "type": "movie", "status": 99, "media": {"id": 101, "tmdbId": 99001}},
                {"id": 5, "type": "movie", "status": None, "media": {"id": 101, "tmdbId": 99001}},
                {"id": 6, "type": "movie", "status": True, "media": {"id": 101, "tmdbId": 99001}},
            ):
                rad_i = _FakeRadarr(movies)
                r_i = run_auto_retention_task(
                    radarr=rad_i, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=_FakeSeerr(configured=True), sab=_FakeSab(),
                    guard=_FakeGuard(), settings=s, seerr_requests=[active_req],
                    total_bytes=100, used_bytes=97, active_terms=set(),
                    guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                )
                self.assertEqual(rad_i.deleted, [])
                self.assertEqual(r_i["stats"]["seerr_active_request"], 1)

            # Unrelated TV season (S2) stays eligible while S1 is protected by active request
            son_s2 = _FakeSonarr(series, eps, efiles)
            seerr_s2 = _FakeSeerr(configured=True)
            r_s2 = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son_s2, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=seerr_s2, sab=_FakeSab(),
                guard=_FakeGuard(), settings=s,
                seerr_requests=[{
                    "id": 22, "type": "tv", "status": 2,
                    "media": {"id": 202, "tmdbId": 99001, "tvdbId": 88001, "status": 3},
                    "seasons": [{"seasonNumber": 1}],
                }],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_s2["ok"])
            self.assertEqual(son_s2.deleted_files, [102])
            self.assertEqual(seerr_s2.deleted_reqs, [])

            # Same TMDB across movie/tv does NOT cross-block movie deletion
            rad_cross = _FakeRadarr(movies)
            r_cross = run_auto_retention_task(
                radarr=rad_cross, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(configured=True), sab=_FakeSab(),
                guard=_FakeGuard(), settings=s,
                seerr_requests=[{
                    "id": 22, "type": "tv", "status": 1,
                    "media": {"id": 202, "tmdbId": 99001, "tvdbId": 88001, "status": 2},
                    "seasons": [{"seasonNumber": 1}],
                }],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertEqual(rad_cross.deleted, [10])
            self.assertTrue(r_cross["ok"])

            # Positive controls: fulfilled/completed/declined requests allow legitimate retention
            for fulfilled_req in (
                {"id": 31, "type": "movie", "status": 2, "media": {"id": 301, "tmdbId": 99001, "status": 5}},
                {"id": 32, "type": "movie", "status": 5, "media": {"id": 302, "tmdbId": 99001}},
                {"id": 33, "type": "movie", "status": 3, "media": {"id": 303, "tmdbId": 99001}},
            ):
                rad_ok = _FakeRadarr(movies)
                r_ok = run_auto_retention_task(
                    radarr=rad_ok, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=_FakeSeerr(configured=True), sab=_FakeSab(),
                    guard=_FakeGuard(), settings=s, seerr_requests=[fulfilled_req],
                    total_bytes=100, used_bytes=85, active_terms=set(),
                    guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                )
                self.assertTrue(r_ok["ok"])
                self.assertEqual(rad_ok.deleted, [10])

            # PARTIALLY_AVAILABLE (4): S1 AVAILABLE(5) eligible, S2 PROCESSING(3) protected
            son_pa = _FakeSonarr(series, eps, efiles)
            r_pa = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son_pa, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(configured=True), sab=_FakeSab(),
                guard=_FakeGuard(), settings=s,
                seerr_requests=[{
                    "id": 44, "type": "tv", "status": 2,
                    "media": {
                        "id": 404, "tmdbId": 99001, "tvdbId": 88001, "status": 4,
                        "seasons": [{"seasonNumber": 1, "status": 5}, {"seasonNumber": 2, "status": 3}],
                    },
                    "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}],
                }],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_pa["ok"])
            self.assertEqual(son_pa.deleted_files, [101])

            # Malformed initial/JIT Seerr payloads and stale/partial cache checks fail closed
            r_mal = run_auto_retention_task(
                radarr=_FakeRadarr(movies), sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(configured=True), sab=_FakeSab(),
                guard=_FakeGuard(), settings=s, seerr_requests=[{"id": 1, "status": 2, "media": {"tmdbId": 99001}}],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_mal["blocked"])
            self.assertEqual(r_mal["reason"], "seerr_request_malformed")

            r_jit_bad = run_auto_retention_task(
                radarr=_FakeRadarr(movies), sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(configured=True), sab=_FakeSab(),
                guard=_FakeGuard(), settings=s, seerr_requests=[],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                refresh_seerr_requests_fn=lambda: ["not-a-dict"],  # type: ignore[list-item]
            )
            self.assertTrue(r_jit_bad["blocked"])
            self.assertEqual(r_jit_bad["reason"], "jit_recheck_failed:seerr_requests_unavailable")

            # ttl=0.0 bypasses cache even at identical monotonic() timestamp, rejects partial non-dict & bool/neg pageInfo
            reqs_seen = [0]

            class _CacheHttp:
                def __init__(self, mode: str) -> None:
                    self.mode = mode

                def request(self, _m, _u, **_kw):
                    reqs_seen[0] += 1
                    if self.mode == "ok":
                        return 200, {"pageInfo": {"results": 1}, "results": [{"id": reqs_seen[0]}]}, None
                    if self.mode == "non_dict":
                        return 200, {"pageInfo": {"results": 1}, "results": ["bad"]}, None
                    if self.mode == "bool_total":
                        return 200, {"pageInfo": {"results": True}, "results": [{"id": 1}]}, None
                    return 200, {"pageInfo": {"results": -1}, "results": [{"id": 1}]}, None

            with mock.patch("toolkit.sync_clients.time.monotonic", return_value=100.0):
                cli = RequestClient("http://127.0.0.1:5055", "k", http=_CacheHttp("ok"))
                self.assertEqual(cli.all_requests_cached(ttl=0.0), [{"id": 1}])
                self.assertEqual(cli.all_requests_cached(ttl=0.0), [{"id": 2}])
                self.assertEqual(reqs_seen[0], 2)
            for mode in ("non_dict", "bool_total", "neg_total"):
                self.assertIsNone(RequestClient("http://127.0.0.1:5055", "k", http=_CacheHttp(mode)).all_requests_cached(ttl=0.0))

    def test_malformed_req_id_and_partial_available_season_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            mf = media / "film.mkv"
            f1 = media / "s1.mkv"
            f2 = media / "s2.mkv"
            mf.write_bytes(b"m")
            f1.write_bytes(b"1")
            f2.write_bytes(b"2")
            movies = [{
                "id": 10, "title": "Film", "tmdbId": 99001, "hasFile": True, "path": str(media), "tags": [],
                "movieFile": {"path": str(mf), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
            }]
            series = [{
                "id": 99, "title": "Show", "tmdbId": 99001, "tvdbId": 88001, "path": str(media), "tags": [],
                "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}],
            }]
            eps = {99: [
                {"id": 1, "seasonNumber": 1, "episodeFileId": 101},
                {"id": 2, "seasonNumber": 2, "episodeFileId": 102},
            ]}
            efiles = {99: [
                {"id": 101, "seasonNumber": 1, "path": str(f1), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
                {"id": 102, "seasonNumber": 2, "path": str(f2), "size": 100, "dateAdded": "2025-01-01T00:00:00Z"},
            ]}
            now_dt = datetime.datetime(2026, 4, 1, tzinfo=UTC)
            s = _opt_in_settings(media, stage3_delete_favorites=True)

            # 1. Exact repro 1c_malformed_req_id_bool (+ False, 0, -1, "bad", None, "") & malformed media.id
            #    Even with a valid media.id=900, malformed req.id MUST fail closed (initial & JIT, Stage 1 & 3).
            for bad_id in (True, False, 0, -1, "bad", None, ""):
                bad_tv = {
                    "id": bad_id, "type": "tv", "status": 2,
                    "media": {"id": 900, "tmdbId": 99001, "tvdbId": 88001, "status": 5},
                    "seasons": [{"seasonNumber": 1}],
                }
                son = _FakeSonarr(series, eps, efiles)
                seerr = _FakeSeerr(configured=True)
                r_init = run_auto_retention_task(
                    radarr=_FakeRadarr([]), sonarr=son, jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=seerr, sab=_FakeSab(),
                    guard=_FakeGuard(), settings=s, seerr_requests=[bad_tv],
                    total_bytes=100, used_bytes=97, active_terms=set(),
                    guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                )
                self.assertEqual(r_init["deleted"], [])
                self.assertEqual(son.deleted_files, [])
                self.assertEqual(seerr.deleted_reqs, [])
                self.assertEqual(r_init["stats"]["seerr_id_conflict"], 1)

                son_j = _FakeSonarr(series, eps, efiles)
                seerr_j = _FakeSeerr(configured=True)
                r_jit = run_auto_retention_task(
                    radarr=_FakeRadarr([]), sonarr=son_j, jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=seerr_j, sab=_FakeSab(),
                    guard=_FakeGuard(), settings=s, seerr_requests=[],
                    total_bytes=100, used_bytes=85, active_terms=set(),
                    guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                    refresh_seerr_requests_fn=lambda req=bad_tv: [req],
                )
                self.assertEqual(r_jit["deleted"], [])
                self.assertEqual(son_j.deleted_files, [])
                self.assertEqual(seerr_j.deleted_reqs, [])
                self.assertTrue(any("policy_drifted_before_delete" in e for e in r_jit["errors"]))

            # Movie with malformed req.id (valid media.id=900) and malformed media.id (valid req.id=9)
            for bad_movie_req in (
                {"id": True, "type": "movie", "status": 2, "media": {"id": 900, "tmdbId": 99001, "status": 5}},
                {"id": 9, "type": "movie", "status": 2, "media": {"id": True, "tmdbId": 99001, "status": 5}},
                {"id": 9, "type": "movie", "status": 2, "media": {"id": 0, "tmdbId": 99001, "status": 5}},
            ):
                rad_b = _FakeRadarr(movies)
                seerr_b = _FakeSeerr(configured=True)
                r_mb = run_auto_retention_task(
                    radarr=rad_b, sonarr=_FakeSonarr([], {}, {}), jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=seerr_b, sab=_FakeSab(),
                    guard=_FakeGuard(), settings=s, seerr_requests=[bad_movie_req],
                    total_bytes=100, used_bytes=97, active_terms=set(),
                    guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                )
                self.assertEqual(rad_b.deleted, [])
                self.assertEqual(seerr_b.deleted_media, [])
                self.assertEqual(r_mb["stats"]["seerr_id_conflict"], 1)

            # Unrelated request with malformed req.id MUST NOT block an unrelated TV series
            son_unrel = _FakeSonarr(series, eps, efiles)
            seerr_unrel = _FakeSeerr(configured=True)
            r_unrel = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son_unrel, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=seerr_unrel, sab=_FakeSab(),
                guard=_FakeGuard(), settings=s,
                seerr_requests=[{
                    "id": True, "type": "tv", "status": 2,
                    "media": {"id": 777, "tmdbId": 55555, "tvdbId": 44444, "status": 5},
                    "seasons": [{"seasonNumber": 1}],
                }],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_unrel["ok"])
            self.assertEqual(son_unrel.deleted_files, [101])
            self.assertEqual(seerr_unrel.deleted_reqs, [])

            # Positive control: valid req.id=9 + valid IDs deletes S1 and request 9
            son_ok = _FakeSonarr(series, eps, efiles)
            seerr_ok = _FakeSeerr(configured=True)
            r_ok = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son_ok, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=seerr_ok, sab=_FakeSab(),
                guard=_FakeGuard(), settings=s,
                seerr_requests=[{
                    "id": 9, "type": "tv", "status": 2,
                    "media": {"id": 900, "tmdbId": 99001, "tvdbId": 88001, "status": 5},
                    "seasons": [{"seasonNumber": 1}],
                }],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_ok["ok"])
            self.assertEqual(son_ok.deleted_files, [101])
            self.assertEqual(seerr_ok.deleted_reqs, [9])

            # 2. Real negative & positive TV deletion_sync fixtures (episodeFileCount=2 + missing path!)
            son_ds = mock.Mock(configured=True)
            son_ds.library.return_value = [{
                "id": 99, "title": "Missing TV Show", "tmdbId": 99001, "tvdbId": 88001,
                "statistics": {"episodeFileCount": 2}, "path": str(media / "missing_tv_dir"), "tags": [],
            }]
            son_ds.tags.return_value = {}
            for bad_id in (True, None, 0, "bad"):
                seerr_ds = _FakeSeerr(configured=True)
                ds_neg = run_deletion_sync_task(
                    radarr=mock.Mock(configured=False), sonarr=son_ds, media_dir=str(media),
                    protected_tags=frozenset(), active_terms=set(), retention_delete_enabled=True,
                    mount_ok=True, apply_actions=True, seerr=seerr_ds,
                    seerr_requests=[{
                        "id": bad_id, "type": "tv", "status": 2,
                        "media": {"id": 900, "tmdbId": 99001, "tvdbId": 88001, "status": 5},
                        "seasons": [{"seasonNumber": 1}],
                    }],
                    sync_seerr_requests=True, missing_tracker=None,
                )
                self.assertEqual(len(ds_neg["proposals"]), 1)
                self.assertFalse(ds_neg["ok"])
                self.assertTrue(ds_neg["blocked"])
                self.assertTrue(ds_neg["dry_run"])
                self.assertEqual(ds_neg["reason"], "seerr_id_conflict")
                self.assertEqual(ds_neg["request_proposals"], [])
                son_ds.delete_item.assert_not_called()
                self.assertEqual(seerr_ds.deleted_reqs, [])

            # Unrelated TV request with malformed req.id does NOT block missing_tv_dir
            ds_iso = run_deletion_sync_task(
                radarr=mock.Mock(configured=False), sonarr=son_ds, media_dir=str(media),
                protected_tags=frozenset(), active_terms=set(), retention_delete_enabled=True,
                mount_ok=True, apply_actions=False, seerr=_FakeSeerr(configured=True),
                seerr_requests=[{
                    "id": True, "type": "tv", "status": 2,
                    "media": {"id": 777, "tmdbId": 55555, "tvdbId": 44444, "status": 5},
                    "seasons": [{"seasonNumber": 1}],
                }],
                sync_seerr_requests=True, missing_tracker=None,
            )
            self.assertTrue(ds_iso["ok"])
            self.assertFalse(ds_iso["blocked"])
            self.assertEqual(len(ds_iso["proposals"]), 1)
            self.assertEqual(ds_iso["request_proposals"], [])

            # Positive TV deletion_sync fixture
            ds_pos = run_deletion_sync_task(
                radarr=mock.Mock(configured=False), sonarr=son_ds, media_dir=str(media),
                protected_tags=frozenset(), active_terms=set(), retention_delete_enabled=True,
                mount_ok=True, apply_actions=False, seerr=_FakeSeerr(configured=True),
                seerr_requests=[{
                    "id": 12, "type": "tv", "status": 2,
                    "media": {"id": 900, "tmdbId": 99001, "tvdbId": 88001, "status": 5},
                    "seasons": [{"seasonNumber": 1}],
                }],
                sync_seerr_requests=True, missing_tracker=None,
            )
            self.assertTrue(ds_pos["ok"])
            self.assertFalse(ds_pos["blocked"])
            self.assertEqual(len(ds_pos["proposals"]), 1)
            self.assertEqual([p["request_id"] for p in ds_pos["request_proposals"]], [12])

            # 3. APPROVED(2) + media.status=PARTIALLY_AVAILABLE(4) matrix
            # 3a: S1 requested & unavailable (status=3), S1 missing from media.seasons, or media.seasons absent -> S1 protected, S2 eligible!
            for partial_media in (
                {"id": 401, "tmdbId": 99001, "tvdbId": 88001, "status": 4, "seasons": [{"seasonNumber": 1, "status": 3}]},
                {"id": 402, "tmdbId": 99001, "tvdbId": 88001, "status": 4, "seasons": [{"seasonNumber": 3, "status": 5}]},
                {"id": 403, "tmdbId": 99001, "tvdbId": 88001, "status": 4},
            ):
                son_p = _FakeSonarr(series, eps, efiles)
                seerr_p = _FakeSeerr(configured=True)
                r_p = run_auto_retention_task(
                    radarr=_FakeRadarr([]), sonarr=son_p, jellyfin=_FakeJellyfin(),
                    maintainerr=_FakeMaint(), seerr=seerr_p, sab=_FakeSab(),
                    guard=_FakeGuard(), settings=s,
                    seerr_requests=[{
                        "id": 44, "type": "tv", "status": 2,
                        "media": partial_media, "seasons": [{"seasonNumber": 1}],
                    }],
                    total_bytes=100, used_bytes=97, active_terms=set(),
                    guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
                )
                self.assertTrue(r_p["ok"])
                self.assertEqual(r_p["stats"]["seerr_active_request"], 1)
                self.assertEqual(son_p.deleted_files, [102])
                self.assertEqual(seerr_p.deleted_reqs, [])

            # 3b: S1 requested & explicitly AVAILABLE(5) under partial media, S2 unavailable (status=3) -> S1 deleted, S2 untouched!
            son_p2 = _FakeSonarr(series, eps, efiles)
            r_p2 = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son_p2, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(configured=True), sab=_FakeSab(),
                guard=_FakeGuard(), settings=s,
                seerr_requests=[{
                    "id": 45, "type": "tv", "status": 2,
                    "media": {
                        "id": 405, "tmdbId": 99001, "tvdbId": 88001, "status": 4,
                        "seasons": [{"seasonNumber": 1, "status": 5}, {"seasonNumber": 2, "status": 3}],
                    },
                    "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}],
                }],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_p2["ok"])
            self.assertEqual(son_p2.deleted_files, [101])

            # 3c: Empty req.seasons under partial media -> S1 (status=5) eligible, S2 (status=3) protected!
            son_p3 = _FakeSonarr(series, eps, efiles)
            r_p3 = run_auto_retention_task(
                radarr=_FakeRadarr([]), sonarr=son_p3, jellyfin=_FakeJellyfin(),
                maintainerr=_FakeMaint(), seerr=_FakeSeerr(configured=True), sab=_FakeSab(),
                guard=_FakeGuard(), settings=s,
                seerr_requests=[{
                    "id": 46, "type": "tv", "status": 2,
                    "media": {
                        "id": 406, "tmdbId": 99001, "tvdbId": 88001, "status": 4,
                        "seasons": [{"seasonNumber": 1, "status": 5}, {"seasonNumber": 2, "status": 3}],
                    },
                    "seasons": [],
                }],
                total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_p3["ok"])
            self.assertEqual(son_p3.deleted_files, [101])


if __name__ == "__main__":
    unittest.main()
