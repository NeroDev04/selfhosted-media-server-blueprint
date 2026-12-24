"""Isolated synthetic tests for scripts/healthcheck.py and scripts/media_audit.py."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import healthcheck  # noqa: E402
import media_audit  # noqa: E402


class _FakeJellyfinHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Healthy")
        elif self.path == "/Sessions":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'[{"NowPlayingItem": {"Id": "demo"}}]')
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, _format: str, *_args: object) -> None:
        return


class HealthAndAuditTests(unittest.TestCase):
    def test_healthcheck_against_local_synthetic_server(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), _FakeJellyfinHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                data = Path(td) / "data"
                media = Path(td) / "media"
                data.mkdir()
                media.mkdir()
                (data / ".mount_ok").write_text("ok\n", encoding="utf-8")
                (media / ".mount_ok").write_text("ok\n", encoding="utf-8")
                res = healthcheck.run_healthcheck(
                    data_dir=str(data),
                    media_dir=str(media),
                    require_separate_device=False,
                    min_root_free_gib=0,
                    min_mem_mib=0,
                    jellyfin_url=f"http://127.0.0.1:{port}",
                    jellyfin_api_key="dummy-test-key",
                )
        finally:
            server.shutdown()
            server.server_close()

        self.assertTrue(res["ok"], res)
        by_name = {c["name"]: c for c in res["checks"]}
        self.assertEqual(by_name["jellyfin_health"]["status"], "ok")
        self.assertIn("1 active playback session", by_name["jellyfin_sessions"]["detail"])

    def test_media_audit_is_read_only_and_detects_junk_and_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "movies"
            (root / "a").mkdir(parents=True)
            (root / "b").mkdir(parents=True)
            f1 = root / "a" / "Example Feature (2024).mkv"
            f2 = root / "b" / "Example.Feature.2024.mkv"
            junk = root / "a" / "trailer.mkv"
            f1.write_bytes(b"123")
            f2.write_bytes(b"456")
            junk.write_bytes(b"789")

            report = media_audit.audit_media_tree(root, media_type="movie", probe=False)
            self.assertTrue(report["read_only"])
            self.assertEqual(report["scanned_videos"], 3)
            self.assertEqual(report["junk_or_temp_files"], ["a/trailer.mkv"])
            self.assertEqual(len(report["potential_duplicates"]), 1)
            # Confirm nothing was removed or renamed
            self.assertTrue(f1.is_file() and f2.is_file() and junk.is_file())


if __name__ == "__main__":
    unittest.main()
