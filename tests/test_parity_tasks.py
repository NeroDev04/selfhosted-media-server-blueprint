"""Positive & negative regression tests for hardened media-sync parity tasks."""

from __future__ import annotations

import datetime
import os
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_tasks import (  # noqa: E402
    run_deletion_sync_task,
    run_force_import_task,
    run_maintainerr_guard_task,
    run_sab_queue_control_task,
    run_sab_tuning_apply_task,
    run_unfound_movies_task,
    run_usenet_cleanup_task,
)


class _StubArr:
    def __init__(self, items=None, tags=None, manual_cands=None, base_url="http://radarr.local", fail_cmd=False) -> None:
        self.configured = True
        self.base_url = base_url
        self._items = items
        self._tags = tags if tags is not None else {}
        self._manual_cands = manual_cands
        self.fail_cmd = fail_cmd
        self.deleted: list[str] = []
        self.commands: list[dict] = []

    def library(self, _ep: str):
        return self._items

    def tags(self):
        return self._tags

    def delete_item(self, ep: str) -> bool:
        self.deleted.append(ep)
        return True

    def manual_import_candidates(self, _folder: str):
        return self._manual_cands

    def post_command(self, cmd: dict) -> bool:
        if self.fail_cmd:
            return False
        self.commands.append(cmd)
        return True


class _StubSeerr:
    def __init__(self, fail_delete: bool = False) -> None:
        self.configured = True
        self.fail_delete = fail_delete
        self.deleted_requests: list[object] = []

    def delete_request(self, rid) -> bool:
        if self.fail_delete:
            return False
        self.deleted_requests.append(rid)
        return True


class _StubMaintainerr:
    def __init__(self, exclusions=None) -> None:
        self.configured = True
        self._excl = exclusions if exclusions is not None else []
        self.added: list[dict] = []

    def exclusions(self):
        return self._excl

    def add_exclusion(self, payload: dict) -> bool:
        self.added.append(payload)
        return True


class _StubJellyfin:
    def __init__(self, users=None, ep_favs=None, items_by_id=None) -> None:
        self.configured = True
        self._users = users or []
        self._ep_favs = ep_favs or {}
        self._items_by_id = items_by_id or {}

    def users(self):
        return self._users

    def user_episode_favorites(self, uid: str):
        return self._ep_favs.get(uid, [])

    def items_by_ids(self, ids: list[str], **_kw):
        return [self._items_by_id[i] for i in ids if i in self._items_by_id]


class _StubSab:
    def __init__(self, fail_key: str | None = None, fail_prio: bool = False) -> None:
        self.configured = True
        self.priorities: list[tuple[str, int]] = []
        self.deleted: list[tuple[str, bool]] = []
        self.misc_set: list[tuple[str, str]] = []
        self.fail_key = fail_key
        self.fail_prio = fail_prio

    def queue_priority(self, nzo_id: str, prio: int) -> bool:
        if self.fail_prio:
            return False
        self.priorities.append((nzo_id, prio))
        return True

    def delete_queue_item(self, nzo_id: str, *, del_files: bool = False) -> bool:
        self.deleted.append((nzo_id, del_files))
        return True

    def set_misc_config(self, keyword: str, value: str) -> bool:
        if self.fail_key == keyword:
            return False
        self.misc_set.append((keyword, value))
        return True


class TestParityTasks(unittest.TestCase):
    def test_all_new_settings_default_off_and_safe(self) -> None:
        s = SyncSettings()
        self.assertFalse(s.live_cards_enabled)
        self.assertTrue(s.live_cards_minimize_data)
        self.assertFalse(s.enable_access_sync)
        self.assertFalse(s.deletion_sync_seerr_requests)
        self.assertEqual(s.deletion_max_per_cycle, 3)
        self.assertEqual(s.maintainerr_min_age_days, 60)
        self.assertFalse(s.enable_unfound_movies)
        self.assertFalse(s.enable_sab_queue_control)
        self.assertFalse(s.sab_purge_deleted)
        self.assertFalse(s.enable_force_import)
        self.assertFalse(s.enable_sab_tuning_apply)

    def test_deletion_sync_binding_expiry_guards_recovery_persist_and_partial_failure(self) -> None:
        radarr = _StubArr(
            items=[
                {"id": 1, "title": "Gone Movie", "path": "/nonexistent/gone", "hasFile": True, "tmdbId": 101, "tags": []},
                {"id": 2, "title": "Active Stream", "path": "/nonexistent/active", "hasFile": True, "tmdbId": 202, "tags": []},
                {"id": 3, "title": "Active Download", "path": "/nonexistent/dl", "hasFile": True, "tmdbId": 303, "tags": []},
                {"id": 4, "title": "Fav Item", "path": "/nonexistent/fav", "hasFile": True, "tmdbId": 404, "tags": [], "isFavorite": True},
                {"id": 5, "title": "Dup Title", "path": "/nonexistent/d1", "hasFile": True, "tmdbId": 501, "tags": []},
                {"id": 6, "title": "Dup Title", "path": "/nonexistent/d2", "hasFile": True, "tmdbId": 502, "tags": []},
            ],
            tags={},
        )
        sonarr = _StubArr(items=[], tags={}, base_url="http://sonarr.local")
        seerr = _StubSeerr()
        seerr_reqs = [
            {"id": 55, "type": "movie", "media": {"tmdbId": 101}},
            {"id": 99, "type": "movie", "media": {"tmdbId": 999}},
        ]
        sessions = [{"NowPlayingItem": {"ProviderIds": {"Tmdb": "202"}}}]
        plan_seen: dict[str, float] = {}

        # Fail-closed if require_sessions=True and sessions unavailable
        r_nosess = run_deletion_sync_task(
            radarr=radarr, sonarr=sonarr, protected_tags=frozenset(), mount_ok=True,
            retention_delete_enabled=True, apply_actions=True, jellyfin_sessions=None, require_sessions=True,
        )
        self.assertTrue(r_nosess["blocked"])
        self.assertEqual(radarr.deleted, [])

        # Preview: only id=1 proposed; stream, download, favorite, and duplicate title skipped
        r_prev = run_deletion_sync_task(
            radarr=radarr, sonarr=sonarr, protected_tags=frozenset({"keep"}), mount_ok=True,
            retention_delete_enabled=True, apply_actions=False, seerr=seerr, seerr_requests=seerr_reqs,
            sync_seerr_requests=True, jellyfin_sessions=sessions, active_terms={"Active Download"},
            require_sessions=True, require_active_terms=True, max_deletions=3,
            require_confirm_hash=True, plan_seen=plan_seen, now=1000.0,
        )
        self.assertEqual(r_prev["recovery_scope"], "metadata_and_requests_only")
        self.assertEqual([p["id"] for p in r_prev["proposals"]], [1])
        self.assertEqual(r_prev["skipped_protected"], 5)
        self.assertEqual([p["request_id"] for p in r_prev["request_proposals"]], [55])

        # Changing path OR tmdbId invalidates old plan_sha256 (regression!)
        radarr_drift = _StubArr(
            items=[{"id": 1, "title": "Gone Movie", "path": "/nonexistent/OTHER", "hasFile": True, "tmdbId": 999, "tags": []}],
            tags={},
        )
        r_drift = run_deletion_sync_task(
            radarr=radarr_drift, sonarr=sonarr, protected_tags=frozenset(), mount_ok=True,
            retention_delete_enabled=True, apply_actions=True, confirm_hash=r_prev["plan_sha256"],
            require_confirm_hash=True, now=1001.0,
        )
        self.assertTrue(r_drift["blocked"])
        self.assertEqual(r_drift["reason"], "confirm_hash_mismatch")
        self.assertEqual(radarr_drift.deleted, [])

        # Expired plan rejected
        r_exp = run_deletion_sync_task(
            radarr=radarr, sonarr=sonarr, protected_tags=frozenset({"keep"}), mount_ok=True,
            retention_delete_enabled=True, apply_actions=True, seerr=seerr, seerr_requests=seerr_reqs,
            sync_seerr_requests=True, jellyfin_sessions=sessions, active_terms={"Active Download"},
            confirm_hash=r_prev["plan_sha256"], require_confirm_hash=True,
            plan_seen=plan_seen, plan_max_age_sec=60.0, now=1200.0,
        )
        self.assertTrue(r_exp["blocked"])
        self.assertEqual(r_exp["reason"], "plan_expired")

        # Recovery persist failure aborts BEFORE delete_item
        rec_log: list[dict] = []
        r_pf = run_deletion_sync_task(
            radarr=radarr, sonarr=sonarr, protected_tags=frozenset({"keep"}), mount_ok=True,
            retention_delete_enabled=True, apply_actions=True, seerr=seerr, seerr_requests=seerr_reqs,
            sync_seerr_requests=True, jellyfin_sessions=sessions, active_terms={"Active Download"},
            confirm_hash=r_prev["plan_sha256"], require_confirm_hash=True,
            recovery_log=rec_log, persist_recovery_fn=lambda _l: False, plan_seen=plan_seen, now=1005.0,
        )
        self.assertTrue(r_pf["blocked"])
        self.assertEqual(radarr.deleted, [])
        self.assertEqual(rec_log, [])

        # Seerr failure after Radarr delete marks partial_failure=True, ok=False (no silent success!)
        seerr_fail = _StubSeerr(fail_delete=True)
        order: list[str] = []

        def _persist(log):
            self.assertEqual(radarr.deleted, [])
            self.assertEqual(len(log), 1)
            order.append("recovery_persisted")
            return True

        r_part = run_deletion_sync_task(
            radarr=radarr, sonarr=sonarr, protected_tags=frozenset({"keep"}), mount_ok=True,
            retention_delete_enabled=True, apply_actions=True, seerr=seerr_fail, seerr_requests=seerr_reqs,
            sync_seerr_requests=True, jellyfin_sessions=sessions, active_terms={"Active Download"},
            confirm_hash=r_prev["plan_sha256"], require_confirm_hash=True,
            recovery_log=rec_log, persist_recovery_fn=_persist, plan_seen=plan_seen, now=1010.0,
        )
        self.assertEqual(order, ["recovery_persisted"])
        self.assertFalse(r_part["ok"])
        self.assertTrue(r_part["partial_failure"])
        self.assertEqual(len(r_part["applied"]), 1)
        self.assertEqual(len(r_part["failed_requests"]), 1)
        self.assertEqual(rec_log[0]["scope"], "metadata_only")

    def test_maintainerr_guard_import_age_and_episode_favorites(self) -> None:
        now = datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc)
        radarr = _StubArr(
            items=[
                {"id": 1, "title": "Fresh Movie", "tmdbId": 11, "mediaServerId": "jf-11", "tags": [], "added": "2026-05-20T00:00:00Z"},
                {"id": 2, "title": "Old Movie", "tmdbId": 22, "mediaServerId": "jf-22", "tags": [], "added": "2025-01-01T00:00:00Z"},
            ]
        )
        sonarr = _StubArr(items=[{"id": 10, "title": "Fav Show", "tmdbId": 33, "mediaServerId": "jf-33", "tags": [], "added": "2025-01-01T00:00:00Z"}])
        jf = _StubJellyfin(
            users=[{"Id": "u1", "Name": "viewer"}, {"Id": "u2", "Name": "svc"}],
            ep_favs={
                "u1": [{"Type": "Episode", "SeriesId": "jf-33", "SeriesName": "Fav Show"}],
                "u2": [{"Type": "Episode", "SeriesId": "jf-ign", "SeriesName": "Ignored"}],
            },
            items_by_id={"jf-33": {"Id": "jf-33", "Type": "Series", "ProviderIds": {"Tmdb": "33"}}},
        )
        maint = _StubMaintainerr()
        res = run_maintainerr_guard_task(
            maintainerr=maint, radarr=radarr, sonarr=sonarr, protected_tags=frozenset({"keep"}),
            apply_actions=True, min_age_days=60, jellyfin=jf, excluded_usernames=frozenset({"svc"}), now=now,
        )
        self.assertEqual({p["media_server_id"] for p in res["applied"]}, {"jf-11", "jf-33"})
        self.assertEqual({p["mediaId"] for p in maint.added}, {"jf-11", "jf-33"})

    def test_unfound_movies_grace_dedup_and_clear(self) -> None:
        alerted: set[str] = set()
        now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc).timestamp()
        movies = [
            {"id": 1, "title": "Too New", "monitored": True, "hasFile": False, "added": "2026-06-01T11:30:00Z"},
            {"id": 2, "title": "Still Missing", "monitored": True, "hasFile": False, "added": "2026-06-01T08:00:00Z"},
        ]
        r1 = run_unfound_movies_task(movies=movies, alerted_ids=alerted, grace_sec=7200, now=now)
        self.assertEqual([a["id"] for a in r1["alerts"]], [2])
        self.assertEqual(run_unfound_movies_task(movies=movies, alerted_ids=alerted, grace_sec=7200, now=now + 60)["alerts"], [])
        run_unfound_movies_task(movies=[{**movies[1], "hasFile": True}], alerted_ids=alerted, grace_sec=7200, now=now + 120)
        self.assertNotIn("2", alerted)
        self.assertTrue(run_unfound_movies_task(movies=None, alerted_ids=alerted, grace_sec=7200, now=now)["blocked"])

    def test_sab_queue_control_order_live_library_purge_guard_and_cap(self) -> None:
        sab = _StubSab()
        q = {
            "slots": [
                {"nzo_id": "ep3", "filename": "Example.Show.S01E03.1080p"},
                {"nzo_id": "ep1", "filename": "Example.Show.S01E01.1080p"},
                {"nzo_id": "ep2", "filename": "Example.Show.S01E02.1080p"},
                {"nzo_id": "gone", "filename": "Deleted Title"},
                {"nzo_id": "readd", "filename": "Readded Movie"},
            ]
        }
        # Fail-closed purge when live_library_titles missing (no priority mutation either!)
        r_blk = run_sab_queue_control_task(
            sab=sab, sab_queue=q, purge_titles={"Deleted Title"}, live_library_titles=None,
            enable_purge=True, libraries_ok=True, apply_actions=True,
        )
        self.assertTrue(r_blk["blocked"])
        self.assertEqual(sab.priorities, [])
        self.assertEqual(sab.deleted, [])

        # Re-added movie in live library MUST NOT be purged
        r_app = run_sab_queue_control_task(
            sab=sab, sab_queue=q, purge_titles={"Deleted Title", "Readded Movie"},
            live_library_titles={"Readded Movie"}, enable_purge=True, libraries_ok=True, apply_actions=True,
        )
        self.assertTrue(r_app["ok"])
        self.assertEqual(sab.priorities, [("ep1", 1), ("ep2", 0), ("ep3", -1)])
        self.assertEqual(sab.deleted, [("gone", False)])

        # Priority failure reported honestly
        sab_fail = _StubSab(fail_prio=True)
        r_fail = run_sab_queue_control_task(sab=sab_fail, sab_queue=q, apply_actions=True)
        self.assertFalse(r_fail["ok"])
        self.assertTrue(r_fail["errors"])

    def test_force_import_rejects_outside_and_symlink_candidate_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dl = Path(td) / "complete"
            dl.mkdir()
            item_dir = dl / "Movie.2025"
            item_dir.mkdir()
            outside = Path(td) / "outside"
            outside.mkdir()
            outside_file = outside / "escape.mkv"
            outside_file.write_bytes(b"data")
            good_file = item_dir / "Movie.2025.mkv"
            good_file.write_bytes(b"data")
            sym_file = item_dir / "link.mkv"
            sym_file.symlink_to(outside_file)

            # Candidate pointing outside downloads_dir or via symlink MUST be rejected (regression!)
            radarr_bad = _StubArr(
                manual_cands=[
                    {"path": str(outside_file), "size": 200 * 1024 * 1024, "movie": {"id": 7}, "rejections": []},
                    {"path": str(sym_file), "size": 200 * 1024 * 1024, "movie": {"id": 7}, "rejections": []},
                ]
            )
            q_rec = [{"trackedDownloadState": "importblocked", "outputPath": str(item_dir), "title": "Movie 2025"}]
            r_bad = run_force_import_task(
                app_name="radarr", client=radarr_bad, queue_records=q_rec, downloads_dir=str(dl), mount_ok=True, apply_actions=True
            )
            self.assertEqual(r_bad["proposals"], [])
            self.assertEqual(radarr_bad.commands, [])

            # Unique safe file succeeds; failed API query sets ok=False
            radarr_ok = _StubArr(
                manual_cands=[
                    {"path": str(item_dir / "sample.mkv"), "size": 200 * 1024 * 1024, "movie": {"id": 7}, "rejections": []},
                    {"path": str(good_file), "size": 200 * 1024 * 1024, "movie": {"id": 7}, "rejections": []},
                ]
            )
            r_ok = run_force_import_task(
                app_name="radarr", client=radarr_ok, queue_records=q_rec, downloads_dir=str(dl), mount_ok=True, apply_actions=True
            )
            self.assertEqual(len(r_ok["applied"]), 1)

            radarr_err = _StubArr(manual_cands=None)
            r_err = run_force_import_task(
                app_name="radarr", client=radarr_err, queue_records=q_rec, downloads_dir=str(dl), mount_ok=True, apply_actions=True
            )
            self.assertFalse(r_err["ok"])
            self.assertTrue(r_err["errors"])

    def test_sab_tuning_apply_saves_backup_and_isolates_failure(self) -> None:
        sab = _StubSab(fail_key="cache_limit")
        backup: dict = {}
        cfg = {"pause_on_post_processing": "0", "direct_unpack": "1", "direct_unpack_threads": "1", "cache_limit": "500M", "par2_threads": "4"}
        r_dry = run_sab_tuning_apply_task(sab=sab, misc_cfg=cfg, backup_store=backup, apply_actions=False)
        self.assertTrue(len(r_dry["proposals"]) >= 3)
        self.assertEqual(backup, {})
        r_app = run_sab_tuning_apply_task(sab=sab, misc_cfg=cfg, backup_store=backup, apply_actions=True)
        self.assertEqual(backup["pause_on_post_processing"], "0")
        self.assertTrue(any("cache_limit" in e for e in r_app["errors"]))

    def test_usenet_cleanup_matches_suffixed_active_downloads_and_fails_closed_on_missing_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td) / "complete"
            comp.mkdir()
            active_folder = comp / "Example.Movie.2025.1080p.WEB-DL"
            active_folder.mkdir()
            stale_folder = comp / "Old.Orphan.2020.1080p"
            stale_folder.mkdir()
            old_ts = 1000.0
            os.utime(active_folder, (old_ts, old_ts))
            os.utime(stale_folder, (old_ts, old_ts))

            # Active download with release suffix MUST be protected (regression!)
            r_clean = run_usenet_cleanup_task(
                downloads_dir=str(comp), active_titles={"Example Movie (2025)"}, mount_ok=True,
                max_age_hours=1.0, now=old_ts + 48 * 3600.0, apply_actions=True,
            )
            self.assertTrue(active_folder.exists())
            self.assertFalse(stale_folder.exists())
            self.assertEqual([a["path"] for a in r_clean["applied"]], ["Old.Orphan.2020.1080p"])

            # Missing incomplete_dir fails closed (no silent skip!)
            r_inc_miss = run_usenet_cleanup_task(
                downloads_dir=str(comp), active_titles=set(), mount_ok=True,
                max_age_hours=1.0, now=old_ts + 48 * 3600.0, apply_actions=True,
                incomplete_dir=str(Path(td) / "does-not-exist"),
            )
            self.assertTrue(r_inc_miss["blocked"])
            self.assertIn("incomplete_dir", r_inc_miss["reason"])


if __name__ == "__main__":
    unittest.main()
