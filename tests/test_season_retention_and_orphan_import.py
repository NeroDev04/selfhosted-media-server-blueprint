"""Tests for season-level retention planning and orphaned alias-match ManualImport."""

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
from toolkit.sync_retention import plan_season_retention_actions  # noqa: E402
from toolkit.sync_tasks import run_orphan_alias_import_task  # noqa: E402


class _StubArr:
    def __init__(self, cands=None, fail_cmd=False) -> None:
        self.configured = True
        self._cands = cands
        self.fail_cmd = fail_cmd
        self.commands: list[dict] = []

    def manual_import_candidates(self, _folder: str):
        return self._cands

    def post_command(self, cmd: dict) -> bool:
        if self.fail_cmd:
            return False
        self.commands.append(cmd)
        return True


class TestSeasonRetentionAndOrphanImport(unittest.TestCase):
    def test_season_retention_protections_and_fail_closed(self) -> None:
        s = SyncSettings()
        now = datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc)
        # Missing API data fails closed
        self.assertTrue(
            plan_season_retention_actions(
                episodes=None, series_tags_by_id={}, active_sessions=[], favorite_episode_ids=set(), settings=s, stage=1, now=now
            )["blocked"]
        )
        # Stage 0 produces zero proposals
        self.assertEqual(
            plan_season_retention_actions(
                episodes=[], series_tags_by_id={}, active_sessions=[], favorite_episode_ids=set(), settings=s, stage=0, now=now
            )["proposals"],
            [],
        )
        episodes = [
            # Eligible old watched season 1
            {"id": "e1", "seriesId": "s1", "seasonNumber": 1, "size_bytes": 1000, "watched": True, "added_at": "2025-01-01T00:00:00Z"},
            # Protected favorited episode in season 2
            {"id": "e2", "seriesId": "s1", "seasonNumber": 2, "size_bytes": 1000, "watched": True, "added_at": "2025-01-01T00:00:00Z"},
            # Latest season 3 (kept by default!)
            {"id": "e3", "seriesId": "s1", "seasonNumber": 3, "size_bytes": 1000, "watched": True, "added_at": "2025-01-01T00:00:00Z"},
            # Protected series tag
            {"id": "e4", "seriesId": "s2", "seasonNumber": 1, "size_bytes": 1000, "watched": True, "added_at": "2025-01-01T00:00:00Z"},
            {"id": "e5", "seriesId": "s2", "seasonNumber": 2, "size_bytes": 1000, "watched": True, "added_at": "2025-01-01T00:00:00Z"},
        ]
        res = plan_season_retention_actions(
            episodes=episodes,
            series_tags_by_id={"s2": ["keep"]},
            active_sessions=[],
            favorite_episode_ids={"e2"},
            settings=s,
            stage=1,
            keep_latest_season=True,
            now=now,
        )
        self.assertTrue(res["ok"] and res["dry_run"])
        self.assertEqual([(p["series_id"], p["season_number"]) for p in res["proposals"]], [("s1", 1)])
        self.assertEqual(res["protected_seasons"], 4)

    def test_orphan_alias_import_unique_containment_and_active_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dl = Path(td) / "complete"
            dl.mkdir()
            active_dir = dl / "Active.Movie.2025.1080p"
            active_dir.mkdir()
            orphan_dir = dl / "Example.Doc.2024.1080p"
            orphan_dir.mkdir()
            orphan_file = orphan_dir / "Example.Doc.2024.mkv"
            orphan_file.write_bytes(b"ok")
            old_ts = 1000.0
            os.utime(orphan_file, (old_ts, old_ts))
            os.utime(active_dir, (old_ts, old_ts))
            os.utime(orphan_dir, (old_ts, old_ts))

            lib = [
                {"id": 10, "title": "Active Movie"},
                {"id": 20, "title": "Example Doc"},
            ]
            radarr = _StubArr(
                cands=[{"path": str(orphan_file), "size": 200 * 1024 * 1024, "quality": {}, "languages": [], "rejections": []}]
            )
            r_dry = run_orphan_alias_import_task(
                app_name="radarr", client=radarr, library_items=lib, active_titles={"Active Movie (2025)"},
                downloads_dir=str(dl), mount_ok=True, now=old_ts + 600, settle_sec=180, apply_actions=False,
            )
            self.assertEqual([p["title"] for p in r_dry["proposals"]], ["Example Doc"])
            self.assertEqual(radarr.commands, [])

            r_app = run_orphan_alias_import_task(
                app_name="radarr", client=radarr, library_items=lib, active_titles={"Active Movie (2025)"},
                downloads_dir=str(dl), mount_ok=True, now=old_ts + 600, settle_sec=180, apply_actions=True,
            )
            self.assertEqual(len(r_app["applied"]), 1)
            self.assertEqual(radarr.commands[0]["name"], "ManualImport")

            # Ambiguous two-item library match -> skipped
            r_amb = run_orphan_alias_import_task(
                app_name="radarr", client=radarr,
                library_items=[{"id": 20, "title": "Example Doc"}, {"id": 21, "title": "Example Doc"}],
                active_titles=set(), downloads_dir=str(dl), mount_ok=True, now=old_ts + 600, settle_sec=180, apply_actions=True,
            )
            self.assertEqual(r_amb["proposals"], [])


if __name__ == "__main__":
    unittest.main()
