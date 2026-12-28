"""Unit tests for scripts/toolkit modules (100% synthetic fixtures)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from toolkit.http_client import ServiceHealth, sanitize_text  # noqa: E402
from toolkit.media_check import is_junk_path, parse_iso_date, validate_video_file  # noqa: E402
from toolkit.media_server_checks import count_active_streams, eligible_human_users, media_playable  # noqa: E402
from toolkit.media_titles import (  # noqa: E402
    filename_mentions_episode,
    filename_mentions_season,
    matches_title,
    normalize_title,
    season_episode_from_text,
)
from toolkit.notify import WebhookNotifier, build_payload  # noqa: E402
from toolkit.state import JsonStore  # noqa: E402
from toolkit.storage import StorageGuard, folder_has_videos  # noqa: E402


class ToolkitTests(unittest.TestCase):
    def test_sanitize_text_masks_secrets(self) -> None:
        raw = "GET https://example.invalid/api?apikey=abc123&token=xyz789 Bearer mysecret.tok /api/webhooks/12345/secretpart"
        clean = sanitize_text(raw)
        self.assertNotIn("abc123", clean)
        self.assertNotIn("xyz789", clean)
        self.assertNotIn("mysecret.tok", clean)
        self.assertNotIn("secretpart", clean)

    def test_service_health_circuit_breaker(self) -> None:
        events: list[tuple[str, bool, int]] = []
        sh = ServiceHealth(("jf",), alert_threshold=2, on_alert=lambda s, ok, n: events.append((s, ok, n)), recovery_sec=999.0)
        sh.record("jf", False)
        self.assertTrue(sh.is_healthy("jf"))
        sh.record("jf", False)
        sh.record("jf", False)
        self.assertFalse(sh.is_healthy("jf"))
        sh.record("jf", True)
        self.assertTrue(sh.is_healthy("jf"))
        self.assertEqual(events, [("jf", False, 2), ("jf", True, 0)])

    def test_json_store_atomic_dirty_check_and_corrupt_backup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            store = JsonStore(mode=0o600)
            self.assertTrue(store.save(str(p), {"a": 1}))
            self.assertFalse(store.save(str(p), {"a": 1}))
            self.assertTrue(store.save(str(p), {"a": 2}))
            self.assertEqual(store.load(str(p), {}), {"a": 2})
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)

            p.write_text("{bad-json", encoding="utf-8")
            self.assertEqual(store.load(str(p), {"fallback": True}), {"fallback": True})
            self.assertTrue(list(Path(td).glob("state.json.corrupt.*")))

    def test_storage_guard_and_folder_has_videos(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            media = Path(td) / "media"
            data.mkdir()
            media.mkdir()
            (data / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (media / ".mount_ok").write_text("ok\n", encoding="utf-8")
            guard_sep = StorageGuard(data_dir=str(data), media_dir=str(media), require_separate_device=True)
            self.assertFalse(guard_sep.verify_integrity()[0])

            guard_same = StorageGuard(data_dir=str(data), media_dir=str(media), require_separate_device=False)
            self.assertTrue(guard_same.verify_integrity()[0])
            self.assertTrue(guard_same.jit_write_probe()[0])

            self.assertFalse(folder_has_videos(str(media)))
            (media / "sub").mkdir()
            (media / "sub" / "Synthetic Video.mp4").write_bytes(b"fake")
            self.assertTrue(folder_has_videos(str(media)))

    def test_media_titles_and_matching(self) -> None:
        self.assertEqual(normalize_title("Example.Movie.2024.1080p.mkv"), "example movie 1080p")
        self.assertTrue(matches_title("Synthetic Story", "Synthetic.Story.2023.1080p.mkv"))
        self.assertFalse(matches_title("Synthetic Story 2", "Synthetic Story 3"))
        self.assertFalse(matches_title("Chronicle II", "Chronicle III"))
        self.assertEqual(season_episode_from_text("Demo.Show.S02E05.mkv"), (2, 5))
        self.assertTrue(filename_mentions_season("Demo.Show.Season.3.mkv", 3))
        self.assertTrue(filename_mentions_episode("Demo.Show.S01E02E03.mkv", 1, 3))
        self.assertFalse(filename_mentions_episode("Demo.Show.S02E03.mkv", 1, 3))

    def test_media_check_junk_and_mock_ffprobe(self) -> None:
        self.assertTrue(is_junk_path("/media/movie/trailer.mkv"))
        self.assertTrue(is_junk_path("/media/incomplete/video.mkv"))
        self.assertFalse(is_junk_path("/media/Example Feature (2024).mkv"))
        self.assertEqual(parse_iso_date("2026-01-02T03:04:05Z").year, 2026)

        with tempfile.TemporaryDirectory() as td:
            vid = Path(td) / "Example Feature (2024).mkv"
            vid.write_bytes(b"x" * 2048)
            fake_probe = {
                "format": {"duration": "600.0"},
                "streams": [{"codec_type": "video", "width": 1920, "height": 1080, "duration": "600.0"}],
            }
            with (
                mock.patch("toolkit.media_check.shutil.which", return_value="/usr/bin/ffprobe"),
                mock.patch("toolkit.media_check.probe_media_file", return_value=fake_probe),
            ):
                ok, reason = validate_video_file(str(vid), "movie", min_movie_bytes=1024)
            self.assertTrue(ok, reason)

    def test_media_server_checks(self) -> None:
        users = [
            {"Id": "1", "Name": "alice", "Policy": {"IsDisabled": False}},
            {"Id": "2", "Name": "svc", "Policy": {"IsDisabled": False}},
            {"Id": "3", "Name": "bob", "Policy": {"IsDisabled": True}},
        ]
        res = eligible_human_users(users, excluded_usernames=frozenset({"svc"}))
        self.assertEqual([u["Id"] for u in res], ["1"])
        item = {
            "LocationType": "FileSystem",
            "RunTimeTicks": 100_000_000,
            "MediaSources": [
                {
                    "Size": 50 * 1024 * 1024,
                    "MediaStreams": [{"Type": "Video", "Width": 1280, "Height": 720}],
                }
            ],
        }
        self.assertTrue(media_playable(item))
        self.assertEqual(count_active_streams([{"NowPlayingItem": {"Id": "x"}}, {}]), 1)

    def test_notify_payload_and_disabled_default(self) -> None:
        p_gen = build_payload("Test", ["token=secret123"], severity="warn", notify_format="generic")
        self.assertEqual(p_gen["severity"], "warn")
        self.assertNotIn("secret123", json.dumps(p_gen))
        p_disc = build_payload("Test", ["ok"], severity="ok", notify_format="discord")
        self.assertIn("embeds", p_disc)
        ok, reason = WebhookNotifier("").send("Test", ["msg"])
        self.assertEqual((ok, reason), (False, "disabled"))

    def test_webhook_notifier_forwards_lang_to_build_payload(self) -> None:
        captured: list[dict] = []

        class _FakeResp:
            status = 204

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def _fake_urlopen(req, timeout=10.0):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        with mock.patch("toolkit.notify._NO_REDIRECT_NO_PROXY_OPENER.open", side_effect=_fake_urlopen):
            n_de = WebhookNotifier("https://discord.com/api/webhooks/1/tok", notify_format="discord", source="media-sync", lang="de")
            self.assertEqual(n_de.send("Störung", ["Dienst: radarr", "Hinweis: Lokal prüfen."], severity="error"), (True, "sent"))
            self.assertEqual(
                n_de.send("Notice", ["Service: radarr", "Action: Check locally."], severity="error", lang="en", card_style="classic"),
                (True, "sent"),
            )

        self.assertEqual(len(captured), 2)
        self.assertIn("PRÜFUNG NÖTIG", captured[0]["embeds"][0]["author"]["name"])
        self.assertIn("Status-Hinweis", captured[0]["embeds"][0]["footer"]["text"])
        self.assertEqual(captured[0]["embeds"][0]["color"], 0xF05264)
        self.assertNotIn("description", captured[0]["embeds"][0])
        self.assertEqual(captured[1]["embeds"][0]["author"]["name"], "ERROR")
        self.assertEqual(captured[1]["embeds"][0]["color"], 0xEF4444)
        self.assertIn("Status Notice", captured[1]["embeds"][0]["footer"]["text"])


if __name__ == "__main__":
    unittest.main()
