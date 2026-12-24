"""Positive & negative tests for extended media-sync parity tasks and default-off gates."""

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
    def __init__(self, items=None, tags=None, manual_cands=None) -> None:
        self.configured = True
        self._items = items
        self._tags = tags if tags is not None else {}
        self._manual_cands = manual_cands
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
        self.commands.append(cmd)
        return True


class _StubSeerr:
    def __init__(self) -> None:
        self.configured = True
        self.deleted_requests: list[object] = []

    def delete_request(self, rid) -> bool:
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
    def __init__(self, users=None, ep_favs=None) -> None:
        self.configured = True
        self._users = users or []
        self._ep_favs = ep_favs or {}

    def users(self):
        return self._users

    def user_episode_favorites(self, uid: str):
        return self._ep_favs.get(uid, [])


class _StubSab:
    def __init__(self, fail_key: str | None = None) -> None:
        self.configured = True
        self.priorities: list[tuple[str, int]] = []
        self.deleted: list[tuple[str, bool]] = []
        self.misc_set: list[tuple[str, str]] = []
        self.fail_key = fail_key

    def queue_priority(self, nzo_id: str, prio: int) -> bool:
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
    def test_all_new_settings_default_off(self) -> None:
        s = SyncSettings()
        self.assertFalse(s.live_cards_enabled)
        self.assertFalse(s.enable_access_sync)
        self.assertFalse(s.deletion_sync_seerr_requests)
        self.assertEqual(s.deletion_max_per_cycle, 3)
        self.assertEqual(s.maintainerr_min_age_days, 60)
        self.assertFalse(s.enable_unfound_movies)
        self.assertFalse(s.enable_sab_queue_control)
        self.assertFalse(s.sab_purge_deleted)
        self.assertFalse(s.enable_force_import)
        self.assertFalse(s.enable_sab_tuning_apply)

    def test_deletion_sync_protections_cap_hash_recovery_and_seerr(self) -> None:
        radarr = _StubArr(
            items=[
                {"id": 1, "title": "Gone Movie", "path": "/nonexistent/gone", "hasFile": True, "tmdbId": 101, "tags": []},
                {"id": 2, "title": "Active Stream", "path": "/nonexistent/active", "hasFile": True, "tmdbId": 202, "tags": []},
                {"id": 3, "title": "Active Download", "path": "/nonexistent/dl", "hasFile": True, "tmdbId": 303, "tags": []},
            ],
            tags={},
        )
        sonarr = _StubArr(items=[], tags={})
        seerr = _StubSeerr()
        seerr_reqs = [
            {"id": 55, "media": {"tmdbId": 101}},
            {"id": 99, "media": {"tmdbId": 999}},  # unrelated; MUST stay untouched
        ]
        sessions = [{"NowPlayingItem": {"ProviderIds": {"Tmdb": "202"}}}]

        # Preview: only id=1 proposed; active stream & download skipped
        r_prev = run_deletion_sync_task(
            radarr=radarr,
            sonarr=sonarr,
            protected_tags=frozenset({"keep"}),
            mount_ok=True,
            retention_delete_enabled=True,
            apply_actions=False,
            seerr=seerr,
            seerr_requests=seerr_reqs,
            sync_seerr_requests=True,
            jellyfin_sessions=sessions,
            active_terms={"Active Download"},
            max_deletions=3,
            require_confirm_hash=True,
        )
        self.assertEqual([p["id"] for p in r_prev["proposals"]], [1])
        self.assertEqual(r_prev["skipped_protected"], 2)
        self.assertEqual([p["request_id"] for p in r_prev["request_proposals"]], [55])
        self.assertEqual(radarr.deleted, [])
        self.assertEqual(seerr.deleted_requests, [])

        # Hash mismatch blocks deletion
        r_mis = run_deletion_sync_task(
            radarr=radarr,
            sonarr=sonarr,
            protected_tags=frozenset({"keep"}),
            mount_ok=True,
            retention_delete_enabled=True,
            apply_actions=True,
            seerr=seerr,
            seerr_requests=seerr_reqs,
            sync_seerr_requests=True,
            jellyfin_sessions=sessions,
            active_terms={"Active Download"},
            max_deletions=3,
            confirm_hash="badhash",
            require_confirm_hash=True,
        )
        self.assertTrue(r_mis["blocked"])
        self.assertEqual(r_mis["reason"], "confirm_hash_mismatch")
        self.assertEqual(radarr.deleted, [])

        # Apply with confirmed hash -> writes recovery log, deletes id=1 & Seerr req 55 only
        rec_log: list[dict] = []
        r_app = run_deletion_sync_task(
            radarr=radarr,
            sonarr=sonarr,
            protected_tags=frozenset({"keep"}),
            mount_ok=True,
            retention_delete_enabled=True,
            apply_actions=True,
            seerr=seerr,
            seerr_requests=seerr_reqs,
            sync_seerr_requests=True,
            jellyfin_sessions=sessions,
            active_terms={"Active Download"},
            max_deletions=3,
            confirm_hash=r_prev["plan_sha256"],
            require_confirm_hash=True,
            recovery_log=rec_log,
            now=1234.0,
        )
        self.assertEqual(len(r_app["applied"]), 1)
        self.assertEqual(len(rec_log), 1)
        self.assertEqual(rec_log[0]["tmdbId"], 101)
        self.assertEqual(seerr.deleted_requests, [55])

        # Cap exceeded blocks batch
        radarr_many = _StubArr(
            items=[
                {"id": i, "title": f"M{i}", "path": f"/nonexistent/m{i}", "hasFile": True, "tags": []}
                for i in range(4)
            ]
        )
        r_cap = run_deletion_sync_task(
            radarr=radarr_many,
            sonarr=sonarr,
            protected_tags=frozenset(),
            mount_ok=True,
            retention_delete_enabled=True,
            apply_actions=True,
            max_deletions=2,
        )
        self.assertTrue(r_cap["blocked"])
        self.assertIn("max_deletions_exceeded", r_cap["reason"])
        self.assertEqual(radarr_many.deleted, [])

        # Missing Seerr requests fails closed when sync_seerr_requests=True
        r_fail = run_deletion_sync_task(
            radarr=radarr,
            sonarr=sonarr,
            protected_tags=frozenset(),
            mount_ok=True,
            retention_delete_enabled=True,
            apply_actions=True,
            seerr=seerr,
            seerr_requests=None,
            sync_seerr_requests=True,
            max_deletions=5,
        )
        self.assertTrue(r_fail["blocked"])

    def test_maintainerr_guard_import_age_and_episode_favorites(self) -> None:
        now = datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc)
        radarr = _StubArr(
            items=[
                {"id": 1, "title": "Fresh Movie", "tmdbId": 11, "tags": [], "added": "2026-05-20T00:00:00Z"},
                {"id": 2, "title": "Old Movie", "tmdbId": 22, "tags": [], "added": "2025-01-01T00:00:00Z"},
            ]
        )
        sonarr = _StubArr(
            items=[
                {"id": 10, "title": "Fav Show", "tmdbId": 33, "tags": [], "added": "2025-01-01T00:00:00Z"},
            ]
        )
        jf = _StubJellyfin(
            users=[{"Id": "u1", "Name": "viewer"}, {"Id": "u2", "Name": "svc"}],
            ep_favs={"u1": [{"SeriesName": "Fav Show"}], "u2": [{"SeriesName": "Ignored"}]},
        )
        maint = _StubMaintainerr()
        res = run_maintainerr_guard_task(
            maintainerr=maint,
            radarr=radarr,
            sonarr=sonarr,
            protected_tags=frozenset({"keep"}),
            apply_actions=True,
            min_age_days=60,
            jellyfin=jf,
            excluded_usernames=frozenset({"svc"}),
            now=now,
        )
        tmdb_ids = {p["tmdb_id"] for p in res["applied"]}
        self.assertEqual(tmdb_ids, {11, 33})

    def test_unfound_movies_grace_dedup_and_clear(self) -> None:
        alerted: set[str] = set()
        now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc).timestamp()
        movies = [
            {"id": 1, "title": "Too New", "monitored": True, "hasFile": False, "added": "2026-06-01T11:30:00Z"},
            {"id": 2, "title": "Still Missing", "monitored": True, "hasFile": False, "added": "2026-06-01T08:00:00Z"},
        ]
        r1 = run_unfound_movies_task(movies=movies, alerted_ids=alerted, grace_sec=7200, now=now)
        self.assertTrue(r1["dry_run"])
        self.assertEqual([a["id"] for a in r1["alerts"]], [2])

        # Second cycle: deduped
        r2 = run_unfound_movies_task(movies=movies, alerted_ids=alerted, grace_sec=7200, now=now + 60)
        self.assertEqual(r2["alerts"], [])

        # Resolved movie cleared from tracker
        r3 = run_unfound_movies_task(
            movies=[{**movies[1], "hasFile": True}],
            alerted_ids=alerted,
            grace_sec=7200,
            now=now + 120,
        )
        self.assertNotIn("2", alerted)
        self.assertEqual(r3["alerts"], [])

        # Unavailable library fails closed
        r_err = run_unfound_movies_task(movies=None, alerted_ids=alerted, grace_sec=7200, now=now)
        self.assertTrue(r_err["blocked"])

    def test_sab_queue_control_order_and_purge_gate(self) -> None:
        sab = _StubSab()
        q = {
            "slots": [
                {"nzo_id": "ep3", "filename": "Example.Show.S01E03.1080p"},
                {"nzo_id": "ep1", "filename": "Example.Show.S01E01.1080p"},
                {"nzo_id": "ep2", "filename": "Example.Show.S01E02.1080p"},
                {"nzo_id": "gone", "filename": "Deleted Title"},
            ]
        }
        # Fail-closed purge when libraries_ok=False
        r_blk = run_sab_queue_control_task(
            sab=sab, sab_queue=q, purge_titles={"Deleted Title"}, enable_purge=True, libraries_ok=False, apply_actions=True
        )
        self.assertTrue(r_blk["blocked"])
        self.assertEqual(sab.deleted, [])

        # Dry-run produces zero API mutations
        r_dry = run_sab_queue_control_task(
            sab=sab, sab_queue=q, purge_titles={"Deleted Title"}, enable_purge=True, libraries_ok=True, apply_actions=False
        )
        self.assertFalse(r_dry["blocked"])
        self.assertEqual(sab.priorities, [])
        self.assertEqual(sab.deleted, [])

        # Apply reorders ep1 high -> ep2 normal -> ep3 low and purges deleted title
        r_app = run_sab_queue_control_task(
            sab=sab, sab_queue=q, purge_titles={"Deleted Title"}, enable_purge=True, libraries_ok=True, apply_actions=True
        )
        self.assertEqual(sab.priorities, [("ep1", 1), ("ep2", 0), ("ep3", -1)])
        self.assertEqual(sab.deleted, [("gone", False)])
        self.assertEqual(len(r_app["applied"]), 4)

    def test_force_import_containment_uniqueness_and_sample_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dl = Path(td) / "complete"
            dl.mkdir()
            item_dir = dl / "Movie.2025"
            item_dir.mkdir()
            outside = Path(td) / "outside"
            outside.mkdir()
            link = dl / "symlink_dir"
            link.symlink_to(outside)

            radarr = _StubArr(
                manual_cands=[
                    {"path": str(item_dir / "sample.mkv"), "size": 200 * 1024 * 1024, "movie": {"id": 7}, "rejections": []},
                    {"path": str(item_dir / "Movie.2025.mkv"), "size": 200 * 1024 * 1024, "movie": {"id": 7}, "rejections": []},
                ]
            )
            q_recs = [
                {"trackedDownloadState": "importblocked", "outputPath": str(outside), "title": "Escape"},
                {"trackedDownloadState": "importblocked", "outputPath": str(link), "title": "Symlink"},
                {"trackedDownloadState": "importblocked", "outputPath": str(item_dir), "title": "Movie 2025"},
            ]
            r_dry = run_force_import_task(
                app_name="radarr", client=radarr, queue_records=q_recs, downloads_dir=str(dl), mount_ok=True, apply_actions=False
            )
            self.assertEqual(len(r_dry["proposals"]), 1)
            self.assertEqual(radarr.commands, [])

            r_app = run_force_import_task(
                app_name="radarr", client=radarr, queue_records=q_recs, downloads_dir=str(dl), mount_ok=True, apply_actions=True
            )
            self.assertEqual(len(r_app["applied"]), 1)
            self.assertEqual(radarr.commands[0]["name"], "ManualImport")

            # Ambiguous multi-file candidate -> skipped (fail-closed)
            radarr_amb = _StubArr(
                manual_cands=[
                    {"path": str(item_dir / "a.mkv"), "size": 200 * 1024 * 1024, "movie": {"id": 7}, "rejections": []},
                    {"path": str(item_dir / "b.mkv"), "size": 200 * 1024 * 1024, "movie": {"id": 7}, "rejections": []},
                ]
            )
            r_amb = run_force_import_task(
                app_name="radarr", client=radarr_amb, queue_records=[q_recs[2]], downloads_dir=str(dl), mount_ok=True, apply_actions=True
            )
            self.assertEqual(r_amb["proposals"], [])
            self.assertEqual(radarr_amb.commands, [])

    def test_sab_tuning_apply_saves_backup_and_isolates_failure(self) -> None:
        sab = _StubSab(fail_key="cache_limit")
        backup: dict = {}
        cfg = {"pause_on_post_processing": "0", "direct_unpack": "1", "direct_unpack_threads": "1", "cache_limit": "500M", "par2_threads": "4"}
        r_dry = run_sab_tuning_apply_task(sab=sab, misc_cfg=cfg, backup_store=backup, apply_actions=False)
        self.assertTrue(len(r_dry["proposals"]) >= 3)
        self.assertEqual(sab.misc_set, [])
        self.assertEqual(backup, {})

        r_app = run_sab_tuning_apply_task(sab=sab, misc_cfg=cfg, backup_store=backup, apply_actions=True)
        self.assertEqual(backup["pause_on_post_processing"], "0")
        self.assertEqual(backup["cache_limit"], "500M")
        self.assertTrue(any("cache_limit" in e for e in r_app["errors"]))
        self.assertTrue(len(r_app["applied"]) >= 2)

    def test_usenet_cleanup_incomplete_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inc = Path(td) / "incomplete"
            inc.mkdir()
            old_dir = inc / "Stale.Incomplete"
            old_dir.mkdir()
            old_ts = 1000.0
            os.utime(old_dir, (old_ts, old_ts))
            r_dry = run_usenet_cleanup_task(
                downloads_dir="",
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=old_ts + 48 * 3600.0,
                apply_actions=False,
                incomplete_dir=str(inc),
                incomplete_max_age_hours=24.0,
            )
            self.assertEqual(len(r_dry["proposals"]), 1)
            self.assertEqual(r_dry["proposals"][0]["kind"], "incomplete")
            self.assertTrue(old_dir.exists())

            r_app = run_usenet_cleanup_task(
                downloads_dir="",
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=old_ts + 48 * 3600.0,
                apply_actions=True,
                incomplete_dir=str(inc),
                incomplete_max_age_hours=24.0,
            )
            self.assertEqual(len(r_app["applied"]), 1)
            self.assertFalse(old_dir.exists())


if __name__ == "__main__":
    unittest.main()
