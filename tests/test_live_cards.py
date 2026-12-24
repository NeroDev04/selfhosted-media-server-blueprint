"""Positive & negative HTTP-contract tests for opt-in live Discord progress cards.

Uses an in-process local loopback HTTP server only (zero external Discord calls).
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_live_cards import (  # noqa: E402
    DiscordLiveTransport,
    LiveCardManager,
    build_live_embed_payload,
    slots_to_card_items,
    validate_poster_url,
    validate_webhook_url,
)


class _MockDiscordState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: list[tuple[str, str, dict]] = []
        self.next_id = 100
        self.return_429_once = False
        self.return_404_on_patch = False


def _start_mock_discord(state: _MockDiscordState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def _send_json(self, code: int, body: dict, headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            payload = self._read_json()
            with state.lock:
                state.calls.append(("POST", self.path, payload))
                if state.return_429_once:
                    state.return_429_once = False
                    self._send_json(429, {"message": "rate limited"}, {"Retry-After": "10"})
                    return
                state.next_id += 1
                mid = str(state.next_id)
            self._send_json(200, {"id": mid})

        def do_PATCH(self) -> None:  # noqa: N802
            payload = self._read_json()
            with state.lock:
                state.calls.append(("PATCH", self.path, payload))
                if state.return_404_on_patch:
                    state.return_404_on_patch = False
                    self._send_json(404, {"message": "unknown message"})
                    return
            self._send_json(200, {"ok": True})

        def do_DELETE(self) -> None:  # noqa: N802
            with state.lock:
                state.calls.append(("DELETE", self.path, {}))
            self.send_response(204)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}/api/webhooks/12345/fake-webhook-token-xyz"


class TestLiveCards(unittest.TestCase):
    def test_defaults_disabled(self) -> None:
        s = SyncSettings()
        self.assertFalse(s.live_cards_enabled)
        self.assertFalse(s.live_cards_delete_on_complete)
        self.assertEqual(s.live_cards_max_active, 5)

    def test_url_and_poster_validation(self) -> None:
        self.assertEqual(validate_webhook_url("https://discord.example.invalid/api/webhooks/1/tok"), (True, "ok"))
        self.assertEqual(validate_webhook_url("http://discord.example.invalid/api/webhooks/1/tok")[0], False)
        self.assertEqual(validate_webhook_url("https://user:pass@discord.example.invalid/api/webhooks/1/tok")[0], False)
        self.assertEqual(validate_webhook_url("http://127.0.0.1:9999/hook", allow_loopback_http=True), (True, "ok"))
        self.assertEqual(validate_webhook_url("http://127.0.0.1:9999/hook", allow_loopback_http=False)[0], False)

        self.assertEqual(validate_poster_url("https://images.tmdb.org/t/p/w500/example.jpg"), "https://images.tmdb.org/t/p/w500/example.jpg")
        self.assertEqual(validate_poster_url("http://images.tmdb.org/t/p/w500/example.jpg"), "")
        self.assertEqual(validate_poster_url("https://127.0.0.1/poster.jpg"), "")
        self.assertEqual(validate_poster_url("https://192.168.1.10/poster.jpg"), "")
        self.assertEqual(validate_poster_url("https://localhost/poster.jpg"), "")
        self.assertEqual(validate_poster_url("https://example.invalid/poster.jpg"), "")
        self.assertEqual(validate_poster_url("https://user:pass@media.example.invalid/poster.jpg"), "")

    def test_embed_sanitizes_secrets_and_disables_mentions(self) -> None:
        payload = build_live_embed_payload(
            title="Show api_key=supersecret123 @everyone",
            stage="Downloading",
            progress_pct=50.0,
            size_mb=2048.0,
            eta="0:12:30",
            quality="1080p / HEVC",
            detail="token=mysecretvalue",
            poster_url="http://127.0.0.1/bad.png",
        )
        raw = json.dumps(payload)
        self.assertNotIn("supersecret123", raw)
        self.assertNotIn("mysecretvalue", raw)
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertNotIn("thumbnail", payload["embeds"][0])
        self.assertIn("2.00 GiB", payload["embeds"][0]["description"])

    def test_dry_run_makes_zero_http_calls(self) -> None:
        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            mgr = LiveCardManager(DiscordLiveTransport(url, allow_loopback_http=True), min_edit_sec=30.0)
            items = slots_to_card_items({"slots": [{"nzo_id": "n1", "filename": "Sample.Movie.2025.1080p", "percentage": "40", "mb": "1000", "status": "Downloading"}]})
            res = mgr.sync(items, now=100.0, apply_actions=False)
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["actions"][0]["op"], "create")
            self.assertEqual(state.calls, [])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_create_noop_throttle_edit_complete_and_no_token_leak(self) -> None:
        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            mgr = LiveCardManager(DiscordLiveTransport(url, allow_loopback_http=True), min_edit_sec=30.0, max_active=2)
            base_slot = {"nzo_id": "n1", "filename": "Example.Doc.2025.1080p.HEVC", "percentage": "20", "mb": "1500", "status": "Downloading"}
            # 1. Create
            r1 = mgr.sync(slots_to_card_items({"slots": [base_slot]}), now=100.0, apply_actions=True)
            self.assertEqual(r1["actions"][0]["op"], "create")
            self.assertEqual(len(state.calls), 1)
            self.assertIn("wait=true", state.calls[0][1])

            # 2. Identical -> idempotent noop
            r2 = mgr.sync(slots_to_card_items({"slots": [base_slot]}), now=110.0, apply_actions=True)
            self.assertEqual(r2["actions"][0]["op"], "noop")
            self.assertEqual(len(state.calls), 1)

            # 3. Same stage within min_edit_sec -> throttled
            upd = {**base_slot, "percentage": "45"}
            r3 = mgr.sync(slots_to_card_items({"slots": [upd]}), now=115.0, apply_actions=True)
            self.assertEqual(r3["actions"][0]["op"], "throttled")
            self.assertEqual(len(state.calls), 1)

            # 4. After min_edit_sec -> PATCH in place
            r4 = mgr.sync(slots_to_card_items({"slots": [upd]}), now=140.0, apply_actions=True)
            self.assertEqual(r4["actions"][0]["op"], "edit")
            self.assertEqual(state.calls[-1][0], "PATCH")

            # 5. Stage change bypasses throttle immediately
            idx_slot = {**base_slot, "percentage": "100", "status": "Indexing"}
            r5 = mgr.sync(slots_to_card_items({"slots": [idx_slot]}), now=145.0, apply_actions=True)
            self.assertEqual(r5["actions"][0]["op"], "edit")

            # 6. Disappeared slot -> Completed update
            r6 = mgr.sync([], now=160.0, apply_actions=True)
            self.assertEqual(r6["actions"][0]["op"], "complete")
            self.assertNotIn("fake-webhook-token-xyz", json.dumps([r1, r2, r3, r4, r5, r6]))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_delete_on_complete_429_cooldown_and_404_recovery(self) -> None:
        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            now_box = [0.0]
            transport = DiscordLiveTransport(url, allow_loopback_http=True, time_fn=lambda: now_box[0])
            mgr = LiveCardManager(transport, min_edit_sec=1.0, delete_on_complete=True)

            # 429 cooldown blocks immediate retry and never leaks webhook token
            state.return_429_once = True
            items = slots_to_card_items({"slots": [{"nzo_id": "z1", "filename": "Test.Title", "percentage": "10", "mb": "500"}]})
            r_429 = mgr.sync(items, now=10.0, apply_actions=True)
            self.assertTrue(any("http_429" in e for e in r_429["errors"]))
            self.assertNotIn("fake-webhook-token-xyz", json.dumps(r_429))
            r_cool = mgr.sync(items, now=12.0, apply_actions=True)
            self.assertTrue(any("rate_limited" in e for e in r_cool["errors"]))
            self.assertEqual(len(state.calls), 1)

            # Advance clock past cooldown -> create succeeds
            now_box[0] = 20.0
            r_ok = mgr.sync(items, now=20.0, apply_actions=True)
            self.assertEqual(r_ok["errors"], [])

            # 404 on PATCH clears stale message_id
            state.return_404_on_patch = True
            items2 = slots_to_card_items({"slots": [{"nzo_id": "z1", "filename": "Test.Title", "percentage": "80", "mb": "500"}]})
            r_404 = mgr.sync(items2, now=25.0, apply_actions=True)
            self.assertTrue(any("http_404_cleared" in e for e in r_404["errors"]))

            # Recreate and delete on complete
            r_rec = mgr.sync(items2, now=30.0, apply_actions=True)
            self.assertEqual(r_rec["actions"][0]["op"], "create")
            r_del = mgr.sync([], now=35.0, apply_actions=True)
            self.assertEqual(r_del["actions"][0]["op"], "delete")
            self.assertEqual(state.calls[-1][0], "DELETE")
            self.assertEqual(r_del["tracked_count"], 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_max_active_cap(self) -> None:
        slots = [{"nzo_id": f"n{i}", "filename": f"Item.{i}", "percentage": "10", "mb": "100"} for i in range(8)]
        items = slots_to_card_items({"slots": slots}, max_active=3)
        self.assertEqual(len(items), 3)


if __name__ == "__main__":
    unittest.main()
