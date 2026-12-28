"""Unit tests for optional opt-in media-sync task modules (scripts/toolkit/sync_tasks.py)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_media_ops import RetryCircuitBreaker  # noqa: E402
from toolkit.sync_tasks import (  # noqa: E402
    render_pipeline_summary,
    run_auto_import_task,
    run_backlog_search_task,
    run_deletion_sync_task,
    run_favorite_sync_task,
    run_maintainerr_guard_task,
    run_queue_healing_task,
    run_request_healing_task,
    run_usenet_cleanup_task,
)


class _StubClient:
    configured = True

    def __init__(self, *, items=None, tags=None, users=None, favs=None, exclusions=None) -> None:
        self._items = items or []
        self._tags = tags or {}
        self._users = users or []
        self._favs = favs or []
        self._exclusions = exclusions if exclusions is not None else []
        self.commands: list[dict] = []
        self.removed_queue: list[int | str] = []
        self.updated_items: list[tuple[str, dict]] = []
        self.deleted: list[str] = []
        self.retries: list[int | str] = []
        self.added_exclusions: list[dict] = []

    def post_command(self, payload: dict) -> bool:
        self.commands.append(payload)
        return True

    def remove_queue_item(self, queue_id: int | str, **_: object) -> bool:
        self.removed_queue.append(queue_id)
        return True

    def library(self, endpoint: str) -> list[dict]:
        return list(self._items)

    def tags(self) -> dict[int, str]:
        return dict(self._tags)

    def ensure_tag(self, label: str) -> int:
        next_id = max(self._tags.keys(), default=0) + 1
        self._tags[next_id] = label
        return next_id

    def update_item(self, endpoint: str, item: dict) -> bool:
        self.updated_items.append((endpoint, item))
        return True

    def delete_item(self, endpoint: str) -> bool:
        self.deleted.append(endpoint)
        return True

    def users(self) -> list[dict]:
        return list(self._users)

    def user_favorites(self, user_id: str) -> list[dict]:
        return list(self._favs)

    def exclusions(self) -> list[dict]:
        return list(self._exclusions)

    def add_exclusion(self, payload: dict) -> bool:
        self.added_exclusions.append(payload)
        return True

    def retry_request(self, request_id: int | str) -> bool:
        self.retries.append(request_id)
        return True


class SyncTasksTests(unittest.TestCase):
    def test_auto_import_and_queue_healing_gates(self) -> None:
        radarr = _StubClient()
        queue = [
            {
                "id": 1,
                "title": "Example.Movie.2025",
                "trackedDownloadStatus": "ok",
                "trackedDownloadState": "importPending",
                "outputPath": "/data/usenet/complete/Example.Movie.2025",
            },
            {
                "id": 2,
                "title": "Corrupt.Release",
                "trackedDownloadStatus": "warning",
                "errorMessage": "corrupt video stream",
            },
        ]
        blocked = run_auto_import_task(app_name="radarr", client=radarr, queue_records=queue, mount_ok=False, apply_actions=True)
        self.assertTrue(blocked["blocked"])
        self.assertEqual(radarr.commands, [])

        dry = run_auto_import_task(app_name="radarr", client=radarr, queue_records=queue, mount_ok=True, apply_actions=False)
        self.assertEqual(len(dry["proposals"]), 1)
        self.assertEqual(radarr.commands, [])

        applied = run_auto_import_task(app_name="radarr", client=radarr, queue_records=queue, mount_ok=True, apply_actions=True)
        self.assertEqual(len(applied["applied"]), 1)
        self.assertEqual(radarr.commands[0]["name"], "DownloadedMoviesScan")

        breaker = RetryCircuitBreaker(max_retries=2, cooldown_sec=600.0)
        settings = SyncSettings(fatal_grace_sec=0.0)
        first_seen: dict[str, float] = {}
        heal = run_queue_healing_task(
            app_name="radarr", client=radarr, queue_records=queue,
            first_seen=first_seen, breaker=breaker, settings=settings, now=1000.0, apply_actions=True,
        )
        self.assertEqual(len(heal["applied"]), 1)
        self.assertEqual(radarr.removed_queue, [2])
        # Second call inside cooldown is skipped
        heal2 = run_queue_healing_task(
            app_name="radarr", client=radarr, queue_records=queue,
            first_seen=first_seen, breaker=breaker, settings=settings, now=1050.0, apply_actions=True,
        )
        self.assertEqual(heal2["applied"], [])

    def test_favorite_sync_maintainerr_guard_backlog_and_request_healing(self) -> None:
        jf = _StubClient(
            users=[{"Id": "u1", "Name": "viewer"}, {"Id": "u2", "Name": "bot"}],
            favs=[{"Name": "Synth Film", "ProviderIds": {"Tmdb": "101"}}],
        )
        radarr = _StubClient(
            items=[
                {"id": 10, "title": "Synth Film", "tmdbId": 101, "mediaServerId": "jf-101", "tags": [], "monitored": True, "hasFile": True},
                {"id": 11, "title": "Missing Film", "tmdbId": 202, "tags": [], "monitored": True, "hasFile": False},
            ],
            tags={1: "keep"},
        )
        sonarr = _StubClient()
        maint = _StubClient(exclusions=[])

        fav = run_favorite_sync_task(
            jellyfin=jf, radarr=radarr, sonarr=sonarr,
            excluded_usernames=frozenset({"bot"}), favorite_tag="favorite", apply_actions=True,
        )
        self.assertEqual(len(fav["applied"]), 1)
        self.assertEqual(radarr.updated_items[0][0], "/api/v3/movie/10")

        # Update stub tag to reflect applied favorite tag for maintainerr guard test
        radarr._items[0]["tags"] = [2]
        mg = run_maintainerr_guard_task(
            maintainerr=maint, radarr=radarr, sonarr=sonarr,
            protected_tags=frozenset({"favorite", "keep"}), apply_actions=True,
        )
        self.assertEqual(len(mg["applied"]), 1)
        self.assertEqual(maint.added_exclusions[0], {"mediaId": "jf-101", "action": 0})

        breaker = RetryCircuitBreaker(max_retries=2, cooldown_sec=600.0)
        bl = run_backlog_search_task(
            app_name="radarr", client=radarr, items=radarr._items,
            breaker=breaker, now=2000.0, apply_actions=True,
        )
        self.assertEqual(len(bl["applied"]), 1)
        self.assertEqual(radarr.commands[0]["movieIds"], [11])

        seerr = _StubClient()
        rh = run_request_healing_task(
            seerr=seerr, requests=[{"id": 77, "status": 4}], breaker=breaker, now=2000.0, apply_actions=True
        )
        self.assertEqual(len(rh["applied"]), 1)
        self.assertEqual(seerr.retries, [77])

    def test_deletion_sync_and_usenet_cleanup_fail_closed(self) -> None:
        radarr = _StubClient(
            items=[
                {"id": 1, "title": "Protected Missing", "path": "/nonexistent/a", "hasFile": True, "tags": [1]},
                {"id": 2, "title": "Unprotected Missing", "path": "/nonexistent/b", "hasFile": True, "tags": []},
            ],
            tags={1: "keep"},
        )
        sonarr = _StubClient()
        # Blocked when retention_delete_enabled is False
        d1 = run_deletion_sync_task(
            radarr=radarr, sonarr=sonarr, protected_tags=frozenset({"keep"}),
            mount_ok=True, retention_delete_enabled=False, apply_actions=True,
        )
        self.assertTrue(d1["blocked"])
        self.assertEqual(radarr.deleted, [])

        # Allowed when all gates pass, still protects tagged item
        d2 = run_deletion_sync_task(
            radarr=radarr, sonarr=sonarr, protected_tags=frozenset({"keep"}),
            mount_ok=True, retention_delete_enabled=True, apply_actions=True,
        )
        self.assertEqual(len(d2["applied"]), 1)
        self.assertEqual(d2["applied"][0]["id"], 2)

        with tempfile.TemporaryDirectory() as td:
            old_dir = Path(td) / "Stale.Release"
            active_dir = Path(td) / "Active.Release"
            old_dir.mkdir()
            active_dir.mkdir()
            old_ts = 1000.0
            os.utime(old_dir, (old_ts, old_ts))
            os.utime(active_dir, (old_ts, old_ts))
            now = old_ts + 100 * 3600.0

            # Fail closed when queue unavailable
            c_fail = run_usenet_cleanup_task(
                downloads_dir=td, active_titles=None, mount_ok=True, max_age_hours=72.0, now=now, apply_actions=True
            )
            self.assertTrue(c_fail["blocked"])
            self.assertTrue(old_dir.exists())

            # Cleans only stale non-active folder
            c_ok = run_usenet_cleanup_task(
                downloads_dir=td, active_titles={"Active Release"}, mount_ok=True, max_age_hours=72.0, now=now, apply_actions=True
            )
            self.assertFalse(old_dir.exists())
            self.assertTrue(active_dir.exists())
            self.assertEqual(len(c_ok["applied"]), 1)

        md = render_pipeline_summary({"dry_run": True, "mount_ok": True, "configured_services": ["radarr"], "tasks": {"auto_import_radarr": d1}})
        self.assertIn("# media-sync Pipeline Summary", md)
        self.assertIn("auto_import_radarr", md)


if __name__ == "__main__":
    unittest.main()
