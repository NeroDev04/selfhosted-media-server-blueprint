"""Behavioral acceptance tests for PR #42 secondary alert cards & 960x200 storage banner."""

from __future__ import annotations

import datetime
from io import BytesIO
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from toolkit.sync_auto_retention import STAGE1_WARNING_COOLDOWN_SEC, WARNING_COOLDOWN_SEC, run_auto_retention_task  # noqa: E402
from toolkit.sync_banners import STORAGE_BANNER_SIZE, banners_available, render_storage_banner  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_media_ops import RetryCircuitBreaker  # noqa: E402
from toolkit.sync_tasks import (  # noqa: E402
    run_backlog_search_task,
    run_orphan_alias_import_task,
    run_request_healing_task,
    run_unfound_movies_task,
)


class _DummyGuard:
    def verify_integrity(self):
        return True, []

    def jit_write_probe(self):
        return True, "ok"


class _DummyJf:
    configured = True

    def users(self):
        return [{"Id": "u1", "Name": "viewer", "Policy": {"IsDisabled": False}}]

    def items(self, item_types="Series"):
        return []

    def user_watch_items(self, user_id):
        return []

    def sessions(self):
        return []


class _DummyArr:
    configured = True

    def library(self, ep):
        return []

    def tags(self):
        return {}


class _DummyMaintainerr:
    configured = False


class _DummySeerr:
    configured = False


class _DummySab:
    configured = True

    def __init__(self) -> None:
        self.paused = False

    def pause(self) -> bool:
        self.paused = True
        return True


class TestStorageBannerAndSecondaryAlerts(unittest.TestCase):
    @unittest.skipUnless(banners_available(), "Pillow not installed")
    def test_render_storage_banner_dimensions_stages_and_no_pillow_fallback(self) -> None:
        from PIL import Image

        for stage, used in ((1, 82.4), (2, 91.2), (3, 96.7)):
            for lang in ("en", "de"):
                png = render_storage_banner(
                    used_pct=used,
                    stage=stage,
                    stage1_trigger_pct=75.0,
                    stage2_trigger_pct=88.0,
                    stage3_trigger_pct=94.0,
                    subtitle=f"Stage {stage} synthetic test",
                    lang=lang,
                )
                self.assertIsInstance(png, bytes)
                img = Image.open(BytesIO(png))
                self.assertEqual(img.size, STORAGE_BANNER_SIZE)
                self.assertEqual(img.format, "PNG")

        with mock.patch("toolkit.sync_banners.banners_available", return_value=False):
            self.assertIsNone(render_storage_banner(used_pct=85.0, stage=1))

    def test_unfound_movies_attaches_real_profile_name(self) -> None:
        now = 1_798_416_000.0
        old = datetime.datetime.fromtimestamp(now - 9000, tz=datetime.timezone.utc).isoformat()
        movies = [{"id": 10, "title": "Quiet Study", "year": 2025, "tmdbId": 55, "monitored": True, "hasFile": False, "status": "released", "isAvailable": True, "added": old, "qualityProfileId": 4}]
        alerted: set[str] = set()
        res = run_unfound_movies_task(
            movies=movies,
            alerted_ids=alerted,
            grace_sec=7200,
            now=now,
            quality_profiles={4: "1080p Standard"},
        )
        self.assertEqual(len(res["alerts"]), 1)
        self.assertEqual(res["alerts"][0]["profile_name"], "1080p Standard")
        self.assertEqual(res["alerts"][0]["tmdb_id"], 55)

    def test_backlog_search_lockout_alert_with_resume_ts_and_dedup(self) -> None:
        now = 1_798_416_000.0
        breaker = RetryCircuitBreaker(max_retries=2, cooldown_sec=60.0, lockout_sec=3600.0, long_lockout_sec=86400.0)
        breaker.record_failure("backlog:sonarr:42", now=now - 100)
        breaker.record_failure("backlog:sonarr:42", now=now - 50)
        items = [{
            "id": 42, "title": "Harbor Log", "monitored": True, "qualityProfileId": 2,
            "statistics": {"episodeFileCount": 0, "episodeCount": 5},
        }]
        r1 = run_backlog_search_task(
            app_name="sonarr",
            client=object(),
            items=items,
            breaker=breaker,
            now=now,
            apply_actions=False,
            quality_profiles={2: "HD Balanced"},
        )
        self.assertEqual(len(r1["lockout_alerts"]), 1)
        alert = r1["lockout_alerts"][0]
        self.assertEqual(alert["profile_name"], "HD Balanced")
        self.assertEqual(alert["resume_ts"], int((now - 50) + 86400.0))

        # Second cycle must NOT emit a duplicate lockout alert
        r2 = run_backlog_search_task(
            app_name="sonarr", client=object(), items=items, breaker=breaker, now=now + 10, apply_actions=False
        )
        self.assertEqual(r2["lockout_alerts"], [])

    def test_request_healing_lockout_alert_respects_requester_opt_in(self) -> None:
        now = 1_798_416_000.0
        reqs = [{"id": 7, "status": 4, "type": "movie", "requestedBy": {"displayName": "Alex"}}]

        b1 = RetryCircuitBreaker(max_retries=1, cooldown_sec=60.0, lockout_sec=3600.0, long_lockout_sec=86400.0)
        b1.record_failure("seerr_retry:7", now=now - 10)
        r_priv = run_request_healing_task(seerr=object(), requests=reqs, breaker=b1, now=now, apply_actions=False, show_requester=False)
        self.assertEqual(len(r_priv["lockout_alerts"]), 1)
        self.assertEqual(r_priv["lockout_alerts"][0]["requester_name"], "")
        # Deduped on repeat
        r_dup = run_request_healing_task(seerr=object(), requests=reqs, breaker=b1, now=now + 5, apply_actions=False, show_requester=False)
        self.assertEqual(r_dup["lockout_alerts"], [])

        b2 = RetryCircuitBreaker(max_retries=1, cooldown_sec=60.0, lockout_sec=3600.0, long_lockout_sec=86400.0)
        b2.record_failure("seerr_retry:7", now=now - 10)
        r_opt = run_request_healing_task(seerr=object(), requests=reqs, breaker=b2, now=now, apply_actions=False, show_requester=True)
        self.assertEqual(r_opt["lockout_alerts"][0]["requester_name"], "Alex")

    def test_orphan_import_emits_unmatched_alert_only_for_valid_video_folders(self) -> None:
        now = 1_798_416_000.0
        with tempfile.TemporaryDirectory() as td:
            dl = Path(td)
            f_unmatched = dl / "Unknown.Movie.2025.1080p"
            f_unmatched.mkdir()
            vid = f_unmatched / "movie.mkv"
            vid.write_bytes(b"0" * (2 * 1024 * 1024))
            os.utime(vid, (now - 600, now - 600))
            os.utime(f_unmatched, (now - 600, now - 600))

            f_sample = dl / "Only.Sample.2025"
            f_sample.mkdir()
            s_vid = f_sample / "movie-sample.mkv"
            s_vid.write_bytes(b"0" * (2 * 1024 * 1024))
            os.utime(s_vid, (now - 600, now - 600))
            os.utime(f_sample, (now - 600, now - 600))

            f_small = dl / "Too.Small.2025"
            f_small.mkdir()
            t_vid = f_small / "tiny.mkv"
            t_vid.write_bytes(b"0" * 1024)
            os.utime(t_vid, (now - 600, now - 600))
            os.utime(f_small, (now - 600, now - 600))

            res = run_orphan_alias_import_task(
                app_name="radarr",
                client=object(),
                library_items=[{"id": 1, "title": "Totally Different Title"}],
                active_titles=set(),
                downloads_dir=str(dl),
                mount_ok=True,
                now=now,
                settle_sec=180.0,
                min_size_mb=1.0,
                apply_actions=False,
            )
            self.assertEqual(len(res["unmatched_alerts"]), 1)
            self.assertEqual(res["unmatched_alerts"][0]["folder"], "Unknown.Movie.2025.1080p")
            self.assertEqual(res["unmatched_alerts"][0]["reason"], "no_library_match")
            self.assertNotIn(str(dl), str(res["unmatched_alerts"]))

    def test_auto_retention_exhausted_alert_cooldown_and_stage_escalation(self) -> None:
        now = 1_798_416_000.0
        with tempfile.TemporaryDirectory() as td:
            settings = SyncSettings(
                media_dir=td,
                dry_run=False,
                enable_auto_retention=True,
                auto_retention_confirm_irreversible=True,
                retention_delete_enabled=True,
            )
            gstate: dict = {"emergency_stage": 0, "emergency_active": False, "sab_paused_by_guardian": False, "failed_cooldowns": {}}
            sab = _DummySab()

            # Stage 1 (82%) exhausted -> emits alert and sets cooldown
            r1 = run_auto_retention_task(
                radarr=_DummyArr(), sonarr=_DummyArr(), jellyfin=_DummyJf(), maintainerr=_DummyMaintainerr(),
                seerr=_DummySeerr(), sab=sab, guard=_DummyGuard(), settings=settings, seerr_requests=[],
                total_bytes=100, used_bytes=82, active_terms=set(), guardian_state=gstate,
                apply_actions=True, now_ts=now,
            )
            self.assertEqual(r1["exhausted_alert"]["stage"], 1)
            self.assertFalse(r1["exhausted_alert"]["sab_paused"])

            # Within S1 cooldown -> suppressed
            r1_dup = run_auto_retention_task(
                radarr=_DummyArr(), sonarr=_DummyArr(), jellyfin=_DummyJf(), maintainerr=_DummyMaintainerr(),
                seerr=_DummySeerr(), sab=sab, guard=_DummyGuard(), settings=settings, seerr_requests=[],
                total_bytes=100, used_bytes=82, active_terms=set(), guardian_state=gstate,
                apply_actions=True, now_ts=now + STAGE1_WARNING_COOLDOWN_SEC - 10,
            )
            self.assertNotIn("exhausted_alert", r1_dup)

            # Escalation to Stage 3 (96%) bypasses S1 cooldown and pauses SABnzbd!
            r3 = run_auto_retention_task(
                radarr=_DummyArr(), sonarr=_DummyArr(), jellyfin=_DummyJf(), maintainerr=_DummyMaintainerr(),
                seerr=_DummySeerr(), sab=sab, guard=_DummyGuard(), settings=settings, seerr_requests=[],
                total_bytes=100, used_bytes=96, active_terms=set(), guardian_state=gstate,
                apply_actions=True, now_ts=now + 60,
            )
            self.assertTrue(sab.paused)
            self.assertEqual(r3["exhausted_alert"]["stage"], 3)
            self.assertTrue(r3["exhausted_alert"]["sab_paused"])

            # After S3 cooldown elapses -> re-emits
            r3_again = run_auto_retention_task(
                radarr=_DummyArr(), sonarr=_DummyArr(), jellyfin=_DummyJf(), maintainerr=_DummyMaintainerr(),
                seerr=_DummySeerr(), sab=sab, guard=_DummyGuard(), settings=settings, seerr_requests=[],
                total_bytes=100, used_bytes=96, active_terms=set(), guardian_state=gstate,
                apply_actions=True, now_ts=now + 60 + WARNING_COOLDOWN_SEC + 1,
            )
            self.assertEqual(r3_again["exhausted_alert"]["stage"], 3)

            # Dry-run never mutates guardian_state cooldowns
            g_dry: dict = {"emergency_stage": 0, "emergency_active": False, "sab_paused_by_guardian": False, "failed_cooldowns": {}}
            r_dry = run_auto_retention_task(
                radarr=_DummyArr(), sonarr=_DummyArr(), jellyfin=_DummyJf(), maintainerr=_DummyMaintainerr(),
                seerr=_DummySeerr(), sab=_DummySab(), guard=_DummyGuard(), settings=settings, seerr_requests=[],
                total_bytes=100, used_bytes=84, active_terms=set(), guardian_state=g_dry,
                apply_actions=False, now_ts=now,
            )
            self.assertEqual(r_dry["exhausted_alert"]["stage"], 1)
            self.assertNotIn("last_exhausted_warn_ts", g_dry)


if __name__ == "__main__":
    unittest.main()
