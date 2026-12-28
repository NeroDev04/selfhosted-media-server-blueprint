"""Isolated regression tests for retention, 3-stage storage, favorite, and Maintainerr safety parity."""

from __future__ import annotations

import dataclasses
import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import media_sync  # noqa: E402
from toolkit.storage import StorageGuard  # noqa: E402
from toolkit.sync_auto_retention import (  # noqa: E402
    expand_stream_keys,
    maintainerr_item_keys,
    priority_sort_key,
    run_auto_retention_task,
)
from toolkit.sync_clients import JellyfinApiClient, MaintainerrClient  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_media_ops import MissingItemTracker  # noqa: E402
from toolkit.sync_retention import (  # noqa: E402
    is_item_protected,
    plan_retention_actions,
    plan_season_retention_actions,
)
from toolkit.sync_season_quarantine import _fetch_favorite_episode_and_series_ids  # noqa: E402
from toolkit.sync_tasks import (  # noqa: E402
    collect_all_favorite_keys,
    run_deletion_sync_task,
    run_favorite_sync_task,
    run_maintainerr_guard_task,
)

UTC = datetime.timezone.utc


class _SequenceGuard:
    def __init__(self, integrity_seq=None, jit_seq=None) -> None:
        self._i_seq = list(integrity_seq or [True])
        self._j_seq = list(jit_seq or [True])
        self.i_calls = 0
        self.j_calls = 0

    def verify_integrity(self):
        idx = min(self.i_calls, len(self._i_seq) - 1)
        self.i_calls += 1
        ok = self._i_seq[idx]
        return ok, ([] if ok else ["mount lost"])

    def jit_write_probe(self):
        idx = min(self.j_calls, len(self._j_seq) - 1)
        self.j_calls += 1
        ok = self._j_seq[idx]
        return ok, ([] if ok else ["ro fs"])


class _FullMaintStub:
    configured = True

    def __init__(
        self,
        *,
        busy: bool = False,
        exclusions=None,
        collections=None,
        col_media=None,
        col_exclusions=None,
        rule_groups=None,
        rule_exclusions=None,
        fail_col_excl: bool = False,
        fail_rule_excl: bool = False,
    ) -> None:
        self.busy = busy
        self._exclusions = exclusions if exclusions is not None else []
        self._collections = collections if collections is not None else []
        self._col_media = col_media or {}
        self._col_excl = col_exclusions or {}
        self._rule_groups = rule_groups if rule_groups is not None else []
        self._rule_excl = rule_exclusions or {}
        self.fail_col_excl = fail_col_excl
        self.fail_rule_excl = fail_rule_excl
        self.removed: list[tuple[int, str]] = []
        self.added_exclusions: list[dict] = []

    def execution_status(self):
        return {"processingQueue": self.busy}

    def exclusions(self):
        return list(self._exclusions)

    def add_exclusion(self, payload):
        self.added_exclusions.append(payload)
        return True

    def collections_with_media(self):
        return list(self._collections)

    def all_collection_media(self, cid):
        return self._col_media.get(int(cid), [])

    def collection_exclusions(self, cid, page=1, size=500):
        if self.fail_col_excl:
            return None
        items = self._col_excl.get(int(cid), [])
        return {"items": items, "totalSize": len(items)}

    def rule_groups(self):
        return list(self._rule_groups)

    def rule_exclusions(self, rulegroup_id=None, media_server_id=None):
        if self.fail_rule_excl:
            return None
        return self._rule_excl.get(rulegroup_id, [])

    def remove_from_collection(self, cid, ms_id):
        self.removed.append((int(cid), str(ms_id)))
        return True


class _HttpStub:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, url: str, **_kw):
        self.calls.append((method, url))
        return self._handler(method, url)


class _ArrStub:
    configured = True

    def __init__(self, items, tags=None, hist=None, efiles=None, eps=None, shist=None, base_url="http://arr.invalid") -> None:
        self._items = items
        self._tags = tags or {}
        self._hist = hist or {}
        self._efiles = efiles or {}
        self._eps = eps or {}
        self._shist = shist or {}
        self.base_url = base_url
        self.deleted: list[int | str] = []
        self.updated: list[tuple[str, dict]] = []

    def library(self, ep: str):
        return list(self._items)

    def tags(self):
        return dict(self._tags)

    def movie_history(self, mid: int):
        return self._hist.get(int(mid), [])

    def episode_files(self, sid: int):
        return self._efiles.get(int(sid), [])

    def episodes(self, sid: int):
        return self._eps.get(int(sid), [])

    def series_import_history(self, sid: int):
        return self._shist.get(int(sid), [])

    def ensure_tag(self, label: str) -> int:
        nid = max(self._tags.keys(), default=0) + 1
        self._tags[nid] = label
        return nid

    def update_item(self, ep: str, obj: dict) -> bool:
        self.updated.append((ep, obj))
        return True

    def delete_movie(self, mid: int, *, delete_files: bool = True) -> bool:
        self.deleted.append((mid, delete_files))
        return True

    def delete_item(self, ep: str) -> bool:
        self.deleted.append(ep)
        return True


class _JfStub:
    configured = True

    def __init__(self, *, users=None, series=None, watch=None, all_favs=None, by_id=None, sessions=None) -> None:
        self._users = users
        self._series = series if series is not None else []
        self._watch = watch or {}
        self._all_favs = all_favs or {}
        self._by_id = by_id or {}
        self._sessions = sessions if sessions is not None else []
        self.refreshed = 0

    def users(self):
        return self._users

    def items(self, item_types=""):
        return self._series

    def items_by_ids(self, ids, fields="ProviderIds,Path"):
        return [self._by_id[i] for i in ids if i in self._by_id]

    def user_watch_items(self, uid: str):
        return self._watch.get(uid)

    def user_all_favorites(self, uid: str):
        return self._all_favs.get(uid)

    def sessions(self):
        return self._sessions

    def trigger_refresh(self) -> bool:
        self.refreshed += 1
        return True


class TestRetentionAndSafetyParity(unittest.TestCase):
    def test_sync_retention_missing_dates_in_progress_and_per_delete_jit(self) -> None:
        s = SyncSettings(dry_run=False, retention_delete_enabled=True, retention_min_days=60, inactive_watch_days=60)
        now = datetime.datetime(2026, 6, 1, tzinfo=UTC)

        # Missing/unparseable import date MUST fail closed in Stages 1, 2, AND 3
        for stage in (1, 2, 3):
            prot, reason = is_item_protected(
                {"id": "1", "added_at": "", "size_bytes": 100},
                stage=stage, now=now, settings=s, protected_keys=set(), active_keys=set(),
            )
            self.assertTrue(prot)
            self.assertEqual(reason, "missing_import_date")
            prot_bad, _ = is_item_protected(
                {"id": "1", "added_at": "not-a-date", "size_bytes": 100},
                stage=stage, now=now, settings=s, protected_keys=set(), active_keys=set(),
            )
            self.assertTrue(prot_bad)

        # watched=True without last_watched_at fails closed in Stage 1; unwatched after 60d is eligible!
        prot_w, r_w = is_item_protected(
            {"id": "2", "added_at": "2026-01-01T00:00:00Z", "watched": True, "last_watched_at": None},
            stage=1, now=now, settings=s, protected_keys=set(), active_keys=set(),
        )
        self.assertTrue(prot_w and r_w == "missing_watch_date")
        prot_unw, r_unw = is_item_protected(
            {"id": "3", "added_at": "2026-01-01T00:00:00Z", "watched": False, "last_watched_at": None},
            stage=1, now=now, settings=s, protected_keys=set(), active_keys=set(),
        )
        self.assertFalse(prot_unw)
        self.assertEqual(r_unw, "stage1_inactive_eligible")

        # in_progress protected in Stages 1 & 2, lifted in Stage 3 (non-favorite)
        self.assertTrue(is_item_protected({"id": "4", "added_at": "2026-01-01T00:00:00Z", "in_progress": True}, stage=1, now=now, settings=s, protected_keys=set(), active_keys=set())[0])
        self.assertTrue(is_item_protected({"id": "4", "added_at": "2026-01-01T00:00:00Z", "in_progress": True}, stage=2, now=now, settings=s, protected_keys=set(), active_keys=set())[0])
        self.assertFalse(is_item_protected({"id": "4", "added_at": "2026-01-01T00:00:00Z", "in_progress": True}, stage=3, now=now, settings=s, protected_keys=set(), active_keys=set())[0])

        # Per-candidate JIT guard: fails before 2nd deletion -> stops immediately!
        items = [
            {"id": "10", "media_type": "movie", "title": "A", "size_bytes": 50, "added_at": "2026-01-01T00:00:00Z"},
            {"id": "11", "media_type": "movie", "title": "B", "size_bytes": 50, "added_at": "2026-01-02T00:00:00Z"},
        ]
        # jit_write_probe: pre-loop=True, item1=True, item2=False
        guard = _SequenceGuard(integrity_seq=[True, True, True], jit_seq=[True, True, False])
        deleted: list[str] = []
        plan = plan_retention_actions(
            items=items, active_sessions=[], exclusions=[], total_bytes=1000, used_bytes=920,
            current_stage=0, settings=s, guard=guard, now=now,
            delete_fn=lambda c: deleted.append(c.item_id) or True, apply=True,
        )
        self.assertTrue(plan.blocked)
        self.assertEqual(deleted, ["10"])
        self.assertGreaterEqual(guard.j_calls, 3)

        # Season planner fails closed on missing episode date OR in_progress in Stage 1/2
        eps = [
            {"id": "e1", "seriesId": "s1", "seasonNumber": 1, "size_bytes": 100, "added_at": ""},
            {"id": "e2", "seriesId": "s1", "seasonNumber": 2, "size_bytes": 100, "added_at": "2025-01-01T00:00:00Z", "in_progress": True},
            {"id": "e3", "seriesId": "s1", "seasonNumber": 3, "size_bytes": 100, "added_at": "2025-01-01T00:00:00Z"},
        ]
        sr = plan_season_retention_actions(
            episodes=eps, series_tags_by_id={}, active_sessions=[], favorite_episode_ids=set(),
            settings=s, stage=2, keep_latest_season=True, now=now,
        )
        self.assertEqual(sr["proposals"], [])
        self.assertEqual(sr["protected_seasons"], 3)

    def test_auto_retention_maintainerr_extended_disabled_user_stream_expand_and_sab_purge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td) / "media"
            mv1 = media / "movies" / "Example Film"
            mv2 = media / "movies" / "Example Film 2"
            mv3 = media / "movies" / "Excluded Via Col"
            mv4 = media / "movies" / "Excluded Via Rule"
            for d in (mv1, mv2, mv3, mv4):
                d.mkdir(parents=True)
                (d / "video.mkv").write_bytes(b"0" * 16)

            d0 = datetime.datetime(2026, 1, 1, tzinfo=UTC)
            now_dt = d0 + datetime.timedelta(days=90)
            movies = [
                {"id": 1, "title": "Example Film", "tmdbId": 101, "hasFile": True, "path": str(mv1), "sizeOnDisk": 500, "tags": [], "movieFile": {"dateAdded": "2026-01-01T00:00:00Z"}},
                {"id": 2, "title": "Example Film 2", "tmdbId": 102, "hasFile": True, "path": str(mv2), "sizeOnDisk": 500, "tags": [], "movieFile": {"dateAdded": "2026-01-01T00:00:00Z"}},
                {"id": 3, "title": "Excluded Via Col", "tmdbId": 103, "hasFile": True, "path": str(mv3), "sizeOnDisk": 900, "tags": [], "movieFile": {"dateAdded": "2026-01-01T00:00:00Z"}},
                {"id": 4, "title": "Excluded Via Rule", "tmdbId": 104, "hasFile": True, "path": str(mv4), "sizeOnDisk": 900, "tags": [], "movieFile": {"dateAdded": "2026-01-01T00:00:00Z"}},
            ]
            hist = {i: [{"eventType": "downloadFolderImported", "date": "2026-01-01T00:00:00Z"}] for i in (1, 2, 3, 4)}
            s = SyncSettings(
                media_dir=str(media), dry_run=False, retention_delete_enabled=True,
                enable_auto_retention=True, auto_retention_confirm_irreversible=True,
                auto_retention_max_per_cycle=1,
            )

            # 1) All human users disabled -> fail closed!
            jf_disabled = _JfStub(users=[{"Id": "u1", "Name": "old", "Policy": {"IsDisabled": True}}])
            r_no_u = run_auto_retention_task(
                radarr=_ArrStub(movies, hist=hist), sonarr=_ArrStub([]), jellyfin=jf_disabled,
                maintainerr=_FullMaintStub(), seerr=mock.Mock(configured=False), sab=mock.Mock(configured=False),
                guard=_SequenceGuard(), settings=s, seerr_requests=[], total_bytes=100, used_bytes=85,
                active_terms=set(), guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_no_u["blocked"] and r_no_u["reason"] == "no_active_human_users")

            # 2) Failed collection_exclusions / rule_exclusions fail closed!
            jf_ok = _JfStub(
                users=[{"Id": "u1", "Name": "viewer"}, {"Id": "u2", "Name": "disabled", "Policy": {"IsDisabled": True}}],
                watch={"u1": [{"Id": "jf-1", "Type": "Movie", "ProviderIds": {"Tmdb": "101"}, "Path": str(mv1 / "video.mkv"), "UserData": {}}]},
            )
            r_ce = run_auto_retention_task(
                radarr=_ArrStub(movies, hist=hist), sonarr=_ArrStub([]), jellyfin=jf_ok,
                maintainerr=_FullMaintStub(collections=[{"id": 7, "isActive": True, "arrAction": 0}], fail_col_excl=True),
                seerr=mock.Mock(configured=False), sab=mock.Mock(configured=False),
                guard=_SequenceGuard(), settings=s, seerr_requests=[], total_bytes=100, used_bytes=85,
                active_terms=set(), guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_ce["blocked"] and "maintainerr_collection_exclusions_unavailable" in r_ce["reason"])

            r_re = run_auto_retention_task(
                radarr=_ArrStub(movies, hist=hist), sonarr=_ArrStub([]), jellyfin=jf_ok,
                maintainerr=_FullMaintStub(rule_groups=[{"id": 3}], fail_rule_excl=True),
                seerr=mock.Mock(configured=False), sab=mock.Mock(configured=False),
                guard=_SequenceGuard(), settings=s, seerr_requests=[], total_bytes=100, used_bytes=85,
                active_terms=set(), guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=1000.0,
            )
            self.assertTrue(r_re["blocked"] and "maintainerr_rule_exclusions_unavailable" in r_re["reason"])

            # 3) Maintainerr collection_exclusions + rule_exclusions protect 103/104 via mediaServerId/mediaData,
            #    maintainerr_queued tie-break picks movie 1 (queued) over larger movie 2,
            #    post-delete calls remove_from_collection(7, "jf-1"), and SAB purge skips sequel "Example Film 2"!
            maint = _FullMaintStub(
                collections=[{"id": 7, "isActive": True, "arrAction": 0, "type": "movie"}],
                col_media={7: [{"mediaServerId": "jf-1", "addDate": "2026-03-01T00:00:00Z", "mediaData": {"id": "jf-1"}}]},
                col_exclusions={7: [{"mediaServerId": "jf-103", "mediaData": {"providerIds": {"tmdb": "103"}}}]},
                rule_groups=[{"id": 3}],
                rule_exclusions={3: [{"mediaData": {"parentItem": {"providerIds": {"Tmdb": ["104"]}}}}]},
            )
            sab_mock = mock.Mock(configured=True)
            sab_mock.delete_queue_item.return_value = True
            sab_q = {
                "slots": [
                    {"nzo_id": "nzo-1", "filename": "Example.Film.2026.1080p"},
                    {"nzo_id": "nzo-2", "filename": "Example.Film.2.2026.1080p"},
                ]
            }
            rad = _ArrStub(movies, hist=hist)
            # Make movie 2 bigger so ONLY maintainerr_queued can explain picking movie 1 first (same day, same tier!)
            movies[1]["sizeOnDisk"] = 999
            r_ok = run_auto_retention_task(
                radarr=rad, sonarr=_ArrStub([]), jellyfin=jf_ok, maintainerr=maint,
                seerr=mock.Mock(configured=False), sab=sab_mock, guard=_SequenceGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state={}, apply_actions=True, now_dt=now_dt, now_ts=2000.0, sab_queue=sab_q,
            )
            self.assertTrue(r_ok["ok"])
            self.assertEqual([d["id"] for d in r_ok["deleted"]], [1])
            self.assertEqual(maint.removed, [(7, "jf-1")])
            sab_mock.delete_queue_item.assert_called_once_with("nzo-1", del_files=False)

            # 4) Dry-run / unconfirmed exhaustion MUST NOT mutate guardian_state; confirmed recovery resets warn stage!
            gs_unconf = {"emergency_stage": 0, "last_exhausted_warn_stage": 0}
            s_unconf = dataclasses.replace(s, auto_retention_confirm_irreversible=False)
            run_auto_retention_task(
                radarr=_ArrStub([]), sonarr=_ArrStub([]), jellyfin=jf_ok, maintainerr=_FullMaintStub(),
                seerr=mock.Mock(configured=False), sab=mock.Mock(configured=False), guard=_SequenceGuard(),
                settings=s_unconf, seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
                guardian_state=gs_unconf, apply_actions=True, now_dt=now_dt, now_ts=3000.0,
            )
            self.assertEqual(gs_unconf["last_exhausted_warn_stage"], 0)

            gs_rec = {"emergency_stage": 2, "last_exhausted_warn_stage": 2, "sab_paused_by_guardian": False}
            run_auto_retention_task(
                radarr=_ArrStub([]), sonarr=_ArrStub([]), jellyfin=jf_ok, maintainerr=_FullMaintStub(),
                seerr=mock.Mock(configured=False), sab=mock.Mock(configured=False), guard=_SequenceGuard(),
                settings=s, seerr_requests=[], total_bytes=100, used_bytes=60, active_terms=set(),
                guardian_state=gs_rec, apply_actions=True, now_dt=now_dt, now_ts=3100.0,
            )
            self.assertEqual(gs_rec["emergency_stage"], 0)
            self.assertEqual(gs_rec["last_exhausted_warn_stage"], 0)

            # 5) Stream expansion matches Path dirname and jf_id without ProviderIds/SeriesName
            ak, _an = expand_stream_keys(
                [{"NowPlayingItem": {"Id": "jf-1", "Path": str(mv2 / "video.mkv")}}],
                jf_id_keys={"jf-1": {"provider:tmdb:101"}},
            )
            self.assertIn("provider:tmdb:101", ak)
            self.assertIn(f"path:{str(mv2).lower()}", ak)

            # 6) maintainerr_item_keys & priority_sort_key tie-breaker
            mk = maintainerr_item_keys(
                {"mediaServerId": "jf-x", "mediaData": {"parentItem": {"providerIds": {"tvdb": "555"}}}},
                jf_id_keys={"jf-x": {"provider:tmdb:111"}},
            )
            self.assertIn("provider:tmdb:111", mk)
            self.assertIn("provider:tvdb:555", mk)
            self.assertLess(
                priority_sort_key({"tier": 1, "import_dt": d0, "kind": "movie", "maintainerr_queued": True, "size_bytes": 10}),
                priority_sort_key({"tier": 1, "import_dt": d0, "kind": "movie", "maintainerr_queued": False, "size_bytes": 999}),
            )

    def test_favorite_sync_season_episode_remake_safety_and_disabled_users(self) -> None:
        jf = _JfStub(
            users=[
                {"Id": "u1", "Name": "alice"},
                {"Id": "u2", "Name": "disabled", "Policy": {"IsDisabled": True}},
            ],
            series=[{"Id": "jf-s1", "ProviderIds": {"Tvdb": "701"}}],
            by_id={"jf-s2": {"Id": "jf-s2", "ProviderIds": {"Tvdb": "702"}}},
            all_favs={
                "u1": [
                    {"Type": "Movie", "Name": "Same Title", "ProviderIds": {"Tmdb": "101"}},
                    {"Type": "Season", "SeriesId": "jf-s1", "Name": "Season 1"},
                    {"Type": "Episode", "SeriesId": "jf-s2", "Name": "Ep 1"},
                ],
                "u2": [{"Type": "Movie", "Name": "Disabled Fav", "ProviderIds": {"Tmdb": "999"}}],
            },
        )
        rad = _ArrStub([
            {"id": 1, "title": "Same Title", "tmdbId": 101, "tags": []},
            {"id": 2, "title": "Same Title", "tmdbId": 202, "tags": []},  # remake MUST NOT collide!
            {"id": 3, "title": "Disabled Fav", "tmdbId": 999, "tags": []},
        ])
        son = _ArrStub([
            {"id": 10, "title": "Show One", "tvdbId": 701, "tags": []},
            {"id": 20, "title": "Show Two", "tvdbId": 702, "tags": []},
        ])
        res = run_favorite_sync_task(
            jellyfin=jf, radarr=rad, sonarr=son,
            excluded_usernames=frozenset(), favorite_tag="favorite", apply_actions=True,
        )
        self.assertFalse(res["blocked"])
        self.assertEqual(
            {(a["service"], a["id"]) for a in res["applied"]},
            {("radarr", 1), ("sonarr", 10), ("sonarr", 20)},
        )

        # Unresolved SeriesId fails closed
        jf_unres = _JfStub(
            users=[{"Id": "u1", "Name": "alice"}],
            all_favs={"u1": [{"Type": "Episode", "SeriesId": "missing", "Name": "Ep 1"}]},
        )
        r_blk = run_favorite_sync_task(
            jellyfin=jf_unres, radarr=rad, sonarr=son,
            excluded_usernames=frozenset(), favorite_tag="favorite", apply_actions=True,
        )
        self.assertTrue(r_blk["blocked"] and r_blk["reason"] == "favorite_parent_unresolved")

        # Season quarantine helper excludes disabled users & fails closed on 0 active humans
        fk, _sn, err = _fetch_favorite_episode_and_series_ids(
            _JfStub(users=[{"Id": "u1", "Name": "off", "Policy": {"IsDisabled": True}}]),
            frozenset(),
        )
        self.assertIsNone(fk)
        self.assertEqual(err, "no_active_human_users")

    def test_maintainerr_guard_collections_import_date_and_partial_outage(self) -> None:
        now = datetime.datetime(2026, 6, 1, tzinfo=UTC)
        # Movie 1 has old request/added="2020-01-01" but FRESH movieFile.dateAdded (10d old -> MUST BE REMOVED!)
        # Movie 2 has missing import date -> MUST BE REMOVED!
        rad = _ArrStub(
            items=[
                {"id": 1, "title": "Late Import", "tmdbId": 11, "hasFile": True, "added": "2020-01-01T00:00:00Z", "tags": [], "movieFile": {"dateAdded": "2026-05-22T00:00:00Z"}},
                {"id": 2, "title": "No Date", "tmdbId": 22, "hasFile": True, "added": "2020-01-01T00:00:00Z", "tags": [], "movieFile": {}},
                {"id": 3, "title": "Safe Old", "tmdbId": 33, "hasFile": True, "added": "2020-01-01T00:00:00Z", "tags": [], "movieFile": {"dateAdded": "2025-01-01T00:00:00Z"}},
            ],
            hist={
                1: [{"eventType": "downloadFolderImported", "date": "2026-05-22T00:00:00Z"}],
                2: [],
                3: [{"eventType": "downloadFolderImported", "date": "2025-01-01T00:00:00Z"}],
            },
        )
        son = _ArrStub([])
        maint_busy = _FullMaintStub(busy=True)
        self.assertTrue(
            run_maintainerr_guard_task(
                maintainerr=maint_busy, radarr=rad, sonarr=son, protected_tags=frozenset({"keep"}), apply_actions=True, min_age_days=53, now=now,
            )["blocked"]
        )

        # Active deleting collection (arrAction=0) + non-deleting collection (arrAction=4)
        cols = [
            {"id": 10, "isActive": True, "arrAction": 0, "type": "movie"},
            {"id": 20, "isActive": True, "arrAction": 4, "type": "movie"},
        ]
        col_media = {
            10: [
                {"mediaServerId": "ms-1", "tmdbId": 11, "mediaData": {"type": "movie", "title": "Late Import"}},
                {"mediaServerId": "ms-2", "tmdbId": 22, "mediaData": {"type": "movie", "title": "No Date"}},
                {"mediaServerId": "ms-3", "tmdbId": 33, "mediaData": {"type": "movie", "title": "Safe Old"}},
            ],
            20: [{"mediaServerId": "ms-1", "tmdbId": 11, "mediaData": {"type": "movie", "title": "Late Import"}}],
        }
        maint = _FullMaintStub(collections=cols, col_media=col_media)
        jf_ok = _JfStub(users=[{"Id": "u1", "Name": "alice"}], watch={"u1": []}, sessions=[])
        res = run_maintainerr_guard_task(
            maintainerr=maint, radarr=rad, sonarr=son, protected_tags=frozenset({"keep"}),
            apply_actions=True, min_age_days=53, jellyfin=jf_ok, now=now,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(maint.removed, [(10, "ms-1"), (10, "ms-2")])  # ms-3 stays, col 20 untouched!

        # Partial Jellyfin outage (users() returns None) -> marks partial_outage=True and removes even ms-3 conservatively!
        maint2 = _FullMaintStub(collections=[cols[0]], col_media={10: col_media[10]})
        jf_down = _JfStub(users=None, sessions=[])
        res_po = run_maintainerr_guard_task(
            maintainerr=maint2, radarr=rad, sonarr=son, protected_tags=frozenset({"keep"}),
            apply_actions=True, min_age_days=53, jellyfin=jf_down, now=now,
        )
        self.assertTrue(res_po["partial_outage"])
        self.assertFalse(res_po["ok"])
        self.assertEqual(maint2.removed, [(10, "ms-1"), (10, "ms-2"), (10, "ms-3")])

    def test_deletion_sync_oserror_debounce_favorites_jit_and_predelete(self) -> None:
        rad = _ArrStub([{"id": 1, "title": "Gone", "path": "/nonexistent/gone", "hasFile": True, "tmdbId": 101, "tags": []}])
        son = _ArrStub([])

        # 1) require_favorites=True with favorite_keys=None fails closed
        r_nf = run_deletion_sync_task(
            radarr=rad, sonarr=son, protected_tags=frozenset(), mount_ok=True,
            retention_delete_enabled=True, apply_actions=True, favorite_keys=None, require_favorites=True,
        )
        self.assertTrue(r_nf["blocked"] and "favorites" in r_nf["reason"])

        # 2) OSError on path existence check treated as PRESENT (fail-closed!)
        with mock.patch("os.path.exists", side_effect=OSError("stale mount")):
            r_os = run_deletion_sync_task(
                radarr=rad, sonarr=son, protected_tags=frozenset(), mount_ok=True,
                retention_delete_enabled=True, apply_actions=True,
            )
        self.assertEqual(r_os["proposals"], [])
        self.assertEqual(rad.deleted, [])

        # 3) MissingItemTracker debounces until min_cycles=2 & min_sec=60
        tr = MissingItemTracker(min_cycles=2, min_sec=60.0)
        r_d1 = run_deletion_sync_task(
            radarr=rad, sonarr=son, protected_tags=frozenset(), mount_ok=True,
            retention_delete_enabled=True, apply_actions=False, missing_tracker=tr, now=100.0,
        )
        self.assertEqual(r_d1["proposals"], [])
        self.assertEqual(len(r_d1["debouncing"]), 1)
        r_d2 = run_deletion_sync_task(
            radarr=rad, sonarr=son, protected_tags=frozenset(), mount_ok=True,
            retention_delete_enabled=True, apply_actions=False, missing_tracker=tr, now=170.0,
        )
        self.assertEqual(len(r_d2["proposals"]), 1)

        # 4) guard.jit_write_probe() failure blocks deletion right before delete_item
        r_jit = run_deletion_sync_task(
            radarr=rad, sonarr=son, protected_tags=frozenset(), mount_ok=True,
            retention_delete_enabled=True, apply_actions=True, guard=_SequenceGuard(jit_seq=[False]),
        )
        self.assertTrue(r_jit["blocked"])
        self.assertEqual(rad.deleted, [])

        # 5) predelete_verify_fn detects newly favorited item or outage and aborts
        r_pv_fav = run_deletion_sync_task(
            radarr=rad, sonarr=son, protected_tags=frozenset(), mount_ok=True,
            retention_delete_enabled=True, apply_actions=True,
            predelete_verify_fn=lambda: (True, set(), {"provider:tmdb:101"}, set()),
        )
        self.assertFalse(r_pv_fav["ok"])
        self.assertEqual(rad.deleted, [])

        r_pv_err = run_deletion_sync_task(
            radarr=rad, sonarr=son, protected_tags=frozenset(), mount_ok=True,
            retention_delete_enabled=True, apply_actions=True,
            predelete_verify_fn=lambda: (False, set(), set(), set()),
        )
        self.assertTrue(r_pv_err["blocked"])
        self.assertEqual(rad.deleted, [])

    def test_clients_extended_endpoints_and_runtime_guards(self) -> None:
        # MaintainerrClient pagination & fail-closed
        def _handler(_method: str, url: str):
            if "/api/collections/overlay-data" in url:
                return 200, [{"id": 5}], None
            if "/api/collections/media/5/content/1" in url:
                return 200, {"items": [{"mediaServerId": "a"}], "totalSize": 2}, None
            if "/api/collections/media/5/content/2" in url:
                return 200, {"items": [{"mediaServerId": "b"}], "totalSize": 2}, None
            if "/api/rules/exclusion" in url:
                return 200, [{"mediaServerId": "c"}], None
            if "/api/rules" in url:
                return 200, [{"id": 9}], None
            if "/api/collections/exclusions/5/content/1" in url:
                return 500, None, "err"
            if "/Users/u1/Items" in url:
                return 200, {"Items": [{"Id": "x", "Type": "Season"}]}, None
            if "/Items?Ids=s1" in url:
                return 200, {"Items": [{"Id": "s1"}]}, None
            return 404, None, "nf"

        http = _HttpStub(_handler)
        mc = MaintainerrClient("http://m.invalid:6246", http=http)
        self.assertEqual(mc.collections_with_media(), [{"id": 5}])
        self.assertEqual(len(mc.all_collection_media(5, size=1) or []), 2)
        self.assertEqual(mc.rule_groups(), [{"id": 9}])
        self.assertEqual(mc.rule_exclusions(rulegroup_id=9), [{"mediaServerId": "c"}])
        self.assertIsNone(mc.collection_exclusions(5))

        jf = JellyfinApiClient("http://jf.invalid:8096", "k", http=http)
        self.assertEqual(jf.user_all_favorites("u1"), [{"Id": "x", "Type": "Season"}])
        self.assertEqual(jf.items_by_ids(["s1"]), [{"Id": "s1"}])

        # _normalize_arr_items MUST NOT fall back to movie.added when movieFile.dateAdded is absent
        norm = media_sync._normalize_arr_items(
            [
                {"id": 1, "title": "No File Date", "added": "2020-01-01T00:00:00Z", "movieFile": {}, "sizeOnDisk": 100},
                {"id": 2, "title": "With File Date", "added": "2020-01-01T00:00:00Z", "movieFile": {"dateAdded": "2026-05-01T00:00:00Z"}, "sizeOnDisk": 100},
            ],
            media_type="movie",
        )
        self.assertEqual(norm[0]["added_at"], "")
        self.assertEqual(norm[1]["added_at"], "2026-05-01T00:00:00Z")

        # MediaSyncRuntime: deletion_sync fails closed on Jellyfin outage & pause_downloader respects opt-in!
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            media = Path(td) / "media"
            data.mkdir()
            media.mkdir()
            (data / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (media / ".mount_ok").write_text("ok\n", encoding="utf-8")
            s = SyncSettings(
                data_dir=str(data), media_dir=str(media), state_file=str(data / "state.json"),
                require_separate_device=False,
                jellyfin_url="http://jf.invalid:8096", jellyfin_key="k",
                radarr_url="http://r.invalid:7878", radarr_key="k",
                sabnzbd_url="http://s.invalid:8080", sabnzbd_key="k",
                dry_run=False, enable_deletion_sync=True, retention_delete_enabled=False,
            )
            rt = media_sync.MediaSyncRuntime(s, apply=True)
            rt.jellyfin = _JfStub(users=None, sessions=[])
            rt.radarr = _ArrStub([{"id": 1, "title": "Missing", "path": str(media / "missing"), "hasFile": True, "tmdbId": 1, "tags": []}])
            rt.radarr.queue = lambda: []  # type: ignore[attr-defined]
            rt.sab = mock.Mock(configured=True)
            rt.sab.queue.return_value = {"slots": []}
            rt.sab.pause.return_value = True
            with mock.patch("media_sync._disk_usage", return_value=(100, 99)):
                cyc = rt.run_cycle(force_all=True, now_epoch=5000.0)
            self.assertTrue(cyc["tasks"]["deletion_sync"]["blocked"])
            self.assertEqual(rt.radarr.deleted, [])
            rt.sab.pause.assert_not_called()  # retention_delete_enabled=False!

            # Default SyncSettings keeps strict 5-cycle / 300s missing-item debounce
            def_s = SyncSettings.from_env()
            self.assertEqual(def_s.deletion_missing_min_cycles, 5)
            self.assertEqual(def_s.deletion_missing_min_sec, 300.0)

            # collect_all_favorite_keys returns None on users outage
            fk, ferr = collect_all_favorite_keys(_JfStub(users=None), frozenset())
            self.assertIsNone(fk)
            self.assertEqual(ferr, "jellyfin_users_unavailable")


if __name__ == "__main__":
    unittest.main()
