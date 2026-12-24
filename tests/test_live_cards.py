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
        self.redirect_hits: list[str] = []
        self.next_id = 100
        self.return_429_once = False
        self.return_404_on_patch = False
        self.return_503_once = False
        self.return_redirect_once = False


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

        def do_GET(self) -> None:  # noqa: N802
            with state.lock:
                state.redirect_hits.append(f"GET:{self.path}")
            self._send_json(200, {"ssrf": True})

        def do_POST(self) -> None:  # noqa: N802
            payload = self._read_json()
            if self.path.startswith("/ssrf-target"):
                with state.lock:
                    state.redirect_hits.append(f"POST:{self.path}")
                self._send_json(200, {"ssrf": True})
                return
            with state.lock:
                state.calls.append(("POST", self.path, payload))
                if state.return_redirect_once:
                    state.return_redirect_once = False
                    self.send_response(302)
                    self.send_header("Location", "/ssrf-target")
                    self.end_headers()
                    return
                if state.return_429_once:
                    state.return_429_once = False
                    self._send_json(429, {"message": "rate limited"}, {"Retry-After": "10"})
                    return
                if state.return_503_once:
                    state.return_503_once = False
                    self._send_json(503, {"message": "upstream unavailable"})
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
    def test_defaults_disabled_and_minimized(self) -> None:
        s = SyncSettings()
        self.assertFalse(s.live_cards_enabled)
        self.assertFalse(s.live_cards_delete_on_complete)
        self.assertTrue(s.live_cards_minimize_data)
        self.assertEqual(s.live_cards_max_active, 5)
        self.assertEqual(s.live_cards_max_creates_per_cycle, 2)

    def test_webhook_and_poster_allowlist_plus_dns_rebinding_guard(self) -> None:
        # Strict Discord webhook allowlist + path check by default
        self.assertEqual(validate_webhook_url("https://discord.com/api/webhooks/123/tok"), (True, "ok"))
        self.assertEqual(validate_webhook_url("https://attacker.example/api/webhooks/1/tok")[0], False)
        self.assertEqual(validate_webhook_url("https://discord.com/other/path")[0], False)
        self.assertEqual(validate_webhook_url("http://discord.com/api/webhooks/1/tok")[0], False)
        self.assertEqual(validate_webhook_url("https://user:pass@discord.example.invalid/api/webhooks/1/tok")[0], False)
        self.assertEqual(validate_webhook_url("https://127.0.0.1/api/webhooks/1/tok")[0], False)
        self.assertEqual(validate_webhook_url("http://127.0.0.1:9999/hook", allow_loopback_http=True), (True, "ok"))
        self.assertEqual(validate_webhook_url("http://127.0.0.1:9999/hook", allow_loopback_http=False)[0], False)

        # Poster URL allowlist + DNS rebinding rejection
        pub_res = lambda _h: ["93.184.216.34"]  # noqa: E731
        priv_res = lambda _h: ["127.0.0.1"]  # noqa: E731
        meta_res = lambda _h: ["169.254.169.254"]  # noqa: E731
        self.assertEqual(
            validate_poster_url("https://images.tmdb.org/t/p/w500/example.jpg", resolver_fn=pub_res),
            "https://images.tmdb.org/t/p/w500/example.jpg",
        )
        self.assertEqual(validate_poster_url("https://attacker.example/poster.jpg", resolver_fn=pub_res), "")
        self.assertEqual(validate_poster_url("https://images.tmdb.org/poster.jpg", resolver_fn=priv_res), "")
        self.assertEqual(validate_poster_url("https://images.tmdb.org/poster.jpg", resolver_fn=meta_res), "")
        self.assertEqual(validate_poster_url("http://images.tmdb.org/poster.jpg", resolver_fn=pub_res), "")
        self.assertEqual(validate_poster_url("https://user:pass@media.example.invalid/poster.jpg", resolver_fn=pub_res), "")

        def _fail_dns(_h: str) -> list[str]:
            raise OSError("dns failure")

        self.assertEqual(validate_poster_url("https://images.tmdb.org/poster.jpg", resolver_fn=_fail_dns), "")

    def test_embed_minimizes_data_sanitizes_secrets_and_disables_mentions(self) -> None:
        items = slots_to_card_items(
            {
                "slots": [
                    {
                        "nzo_id": "secret-nzo-1",
                        "filename": "Example.Doc.2025.1080p.HEVC-PRIVATEGRP",
                        "percentage": "45",
                        "mb": "2048",
                        "status": "Downloading",
                        "poster_url": "https://images.tmdb.org/t/p/w500/example.jpg",
                    }
                ]
            },
            minimize_data=True,
        )
        self.assertNotIn("PRIVATEGRP", items[0]["title"])
        self.assertEqual(items[0]["poster_url"], "")

        payload = build_live_embed_payload(
            title="Show api_key=supersecret123 @everyone",
            stage="Downloading",
            progress_pct=50.0,
            size_mb=2048.0,
            eta="0:12:30",
            quality="1080p / HEVC",
            detail="token=mysecretvalue",
            poster_url="http://127.0.0.1/bad.png",
            resolve_poster_dns=False,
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
            r1 = mgr.sync(slots_to_card_items({"slots": [base_slot]}), now=100.0, apply_actions=True)
            self.assertEqual(r1["actions"][0]["op"], "create")
            self.assertIn("wait=true", state.calls[0][1])

            r2 = mgr.sync(slots_to_card_items({"slots": [base_slot]}), now=110.0, apply_actions=True)
            self.assertEqual(r2["actions"][0]["op"], "noop")
            self.assertEqual(len(state.calls), 1)

            upd = {**base_slot, "percentage": "45"}
            r3 = mgr.sync(slots_to_card_items({"slots": [upd]}), now=115.0, apply_actions=True)
            self.assertEqual(r3["actions"][0]["op"], "throttled")

            r4 = mgr.sync(slots_to_card_items({"slots": [upd]}), now=140.0, apply_actions=True)
            self.assertEqual(r4["actions"][0]["op"], "edit")
            self.assertEqual(state.calls[-1][0], "PATCH")

            idx_slot = {**base_slot, "percentage": "100", "status": "Indexing"}
            r5 = mgr.sync(slots_to_card_items({"slots": [idx_slot]}), now=145.0, apply_actions=True)
            self.assertEqual(r5["actions"][0]["op"], "edit")

            r6 = mgr.sync([], now=160.0, apply_actions=True)
            self.assertEqual(r6["actions"][0]["op"], "complete")
            self.assertNotIn("fake-webhook-token-xyz", json.dumps([r1, r2, r3, r4, r5, r6]))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_redirect_blocked_429_5xx_backoff_404_recovery_and_burst_cap(self) -> None:
        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            now_box = [0.0]
            transport = DiscordLiveTransport(url, allow_loopback_http=True, time_fn=lambda: now_box[0])
            mgr = LiveCardManager(transport, min_edit_sec=1.0, max_creates_per_cycle=2, delete_on_complete=True)
            items = slots_to_card_items({"slots": [{"nzo_id": "z1", "filename": "Test.Title", "percentage": "10", "mb": "500"}]})

            # HTTP 302 redirect MUST NOT be followed (SSRF guard)
            state.return_redirect_once = True
            r_red = mgr.sync(items, now=1.0, apply_actions=True)
            self.assertFalse(r_red["ok"])
            self.assertTrue(any("redirect_rejected" in e for e in r_red["errors"]))
            self.assertEqual(state.redirect_hits, [])

            # 503 triggers exponential backoff cooldown (no flood!)
            now_box[0] = 20.0
            state.return_503_once = True
            r_503 = mgr.sync(items, now=20.0, apply_actions=True)
            self.assertTrue(any("http_503" in e for e in r_503["errors"]))
            prev_calls = len(state.calls)
            r_back = mgr.sync(items, now=21.0, apply_actions=True)
            self.assertTrue(any("rate_limited" in e for e in r_back["errors"]))
            self.assertEqual(len(state.calls), prev_calls)

            # 429 Retry-After cooldown blocks immediate retry and hides token
            now_box[0] = 40.0
            state.return_429_once = True
            r_429 = mgr.sync(items, now=40.0, apply_actions=True)
            self.assertTrue(any("http_429" in e for e in r_429["errors"]))
            self.assertNotIn("fake-webhook-token-xyz", json.dumps(r_429))

            # Advance clock past cooldown -> create succeeds, 404 clears, recreate, delete
            now_box[0] = 60.0
            r_ok = mgr.sync(items, now=60.0, apply_actions=True)
            self.assertTrue(r_ok["ok"])
            state.return_404_on_patch = True
            items2 = slots_to_card_items({"slots": [{"nzo_id": "z1", "filename": "Test.Title", "percentage": "80", "mb": "500"}]})
            r_404 = mgr.sync(items2, now=65.0, apply_actions=True)
            self.assertTrue(any("http_404_cleared" in e for e in r_404["errors"]))
            r_rec = mgr.sync(items2, now=70.0, apply_actions=True)
            self.assertEqual(r_rec["actions"][0]["op"], "create")
            r_del = mgr.sync([], now=75.0, apply_actions=True)
            self.assertEqual(r_del["actions"][0]["op"], "delete")
            self.assertEqual(r_del["tracked_count"], 0)

            # State-loss burst cap: only 2 creates per cycle even with 4 active items
            many = slots_to_card_items(
                {"slots": [{"nzo_id": f"m{i}", "filename": f"Item.{i}", "percentage": "10", "mb": "100"} for i in range(4)]}
            )
            r_burst = mgr.sync(many, now=80.0, apply_actions=True)
            ops = [a["op"] for a in r_burst["actions"]]
            self.assertEqual(ops.count("create"), 2)
            self.assertEqual(ops.count("deferred_burst_cap"), 2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_max_active_cap(self) -> None:
        slots = [{"nzo_id": f"n{i}", "filename": f"Item.{i}", "percentage": "10", "mb": "100"} for i in range(8)]
        items = slots_to_card_items({"slots": slots}, max_active=3)
        self.assertEqual(len(items), 3)


if __name__ == "__main__":
    unittest.main()
