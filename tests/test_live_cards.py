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
        self.multipart_calls: list[tuple[str, str, dict, bytes]] = []
        self.redirect_hits: list[str] = []
        self.next_id = 100
        self.return_429_once = False
        self.return_404_on_patch = False
        self.return_503_once = False
        self.return_redirect_once = False
        self.return_400_on_multipart_once = False


def _parse_multipart_body(raw: bytes, ctype: str) -> tuple[dict, bytes]:
    marker = "boundary="
    if marker not in ctype:
        return {}, b""
    boundary = ctype.split(marker, 1)[1].split(";", 1)[0].strip().strip('"').encode("ascii")
    payload: dict = {}
    file_bytes = b""
    for part in raw.split(b"--" + boundary):
        if b"\r\n\r\n" not in part:
            continue
        hdr, body = part.split(b"\r\n\r\n", 1)
        body = body.rstrip(b"\r\n")
        hdr_s = hdr.decode("utf-8", errors="replace")
        if 'name="payload_json"' in hdr_s:
            payload = json.loads(body.decode("utf-8"))
        elif 'name="files[0]"' in hdr_s:
            file_bytes = body
    return payload, file_bytes


def _start_mock_discord(state: _MockDiscordState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _read_request_body(self) -> tuple[dict, bytes, bool]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}, b"", False
            raw = self.rfile.read(length)
            ctype = str(self.headers.get("Content-Type") or "")
            if "multipart/form-data" in ctype.lower():
                pj, fb = _parse_multipart_body(raw, ctype)
                return pj, fb, True
            return json.loads(raw.decode("utf-8")), b"", False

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
            payload, file_bytes, is_mp = self._read_request_body()
            if self.path.startswith("/ssrf-target"):
                with state.lock:
                    state.redirect_hits.append(f"POST:{self.path}")
                self._send_json(200, {"ssrf": True})
                return
            with state.lock:
                state.calls.append(("POST", self.path, payload))
                if is_mp:
                    state.multipart_calls.append(("POST", self.path, payload, file_bytes))
                if state.return_redirect_once:
                    state.return_redirect_once = False
                    self.send_response(302)
                    self.send_header("Location", "/ssrf-target")
                    self.end_headers()
                    return
                if is_mp and state.return_400_on_multipart_once:
                    state.return_400_on_multipart_once = False
                    self._send_json(400, {"message": "attachment rejected"})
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
            payload, file_bytes, is_mp = self._read_request_body()
            with state.lock:
                state.calls.append(("PATCH", self.path, payload))
                if is_mp:
                    state.multipart_calls.append(("PATCH", self.path, payload, file_bytes))
                if is_mp and state.return_400_on_multipart_once:
                    state.return_400_on_multipart_once = False
                    self._send_json(400, {"message": "attachment rejected"})
                    return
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

    def test_terminal_states_failed_pending_importing_unknown_completed_and_de(self) -> None:
        from toolkit.sync_live_cards import classify_terminal_card_state

        entry = {"message_id": "m1", "title": "Example Film", "last_pct": 64.0, "stage": "downloading"}

        # 1. SAB queue API unavailable -> Unknown (never falsely Completed or Indexing!)
        st, pct, det = classify_terminal_card_state("sab:n1", entry, sab_queue_available=False)
        self.assertEqual(st, "Unknown")
        self.assertEqual(pct, 64.0)
        self.assertNotIn("indexing", det.lower())

        # 2. SAB history Failed -> Failed (even when Radarr queue API is None)
        st, pct, det = classify_terminal_card_state(
            "sab:n1",
            entry,
            sab_queue_available=True,
            sab_history=[{"nzo_id": "n1", "status": "Failed", "fail_message": "/secret/path/raw.mkv"}],
            arr_queues={"radarr": None},
        )
        self.assertEqual(st, "Failed")
        self.assertEqual(pct, 0.0)
        self.assertNotIn("/secret/path", det)

        # 3. Radarr importBlocked/error overrides SAB history Completed -> Failed
        st, pct, det = classify_terminal_card_state(
            "sab:n1",
            entry,
            sab_queue_available=True,
            sab_history=[{"nzo_id": "n1", "status": "Completed"}],
            arr_queues={"radarr": [{"downloadId": "N1", "trackedDownloadStatus": "error", "trackedDownloadState": "importBlocked", "errorMessage": "private/path"}]},
        )
        self.assertEqual(st, "Failed")
        self.assertNotIn("private/path", det)

        # 4. Radarr importPending -> Pending; importing -> Importing
        st_p, _, _ = classify_terminal_card_state(
            "sab:n1", entry, sab_queue_available=True,
            arr_queues={"radarr": [{"downloadId": "n1", "trackedDownloadState": "importPending"}]},
        )
        self.assertEqual(st_p, "Pending")
        st_i, _, _ = classify_terminal_card_state(
            "sab:n1", entry, sab_queue_available=True,
            arr_queues={"radarr": [{"downloadId": "n1", "trackedDownloadState": "importing"}]},
        )
        self.assertEqual(st_i, "Importing")

        # 5. Missing *arr queue without proven failure -> Unknown (never Completed)
        st_u, _, _ = classify_terminal_card_state(
            "sab:n1", entry, sab_queue_available=True,
            sab_history=[{"nzo_id": "n1", "status": "Completed"}],
            arr_queues={"radarr": None},
        )
        self.assertEqual(st_u, "Unknown")

        # 6. Normal clean completion
        st_c, pct_c, _ = classify_terminal_card_state(
            "sab:n1", entry, sab_queue_available=True,
            sab_history=[{"nzo_id": "n1", "status": "Completed"}],
            arr_queues={"radarr": []},
        )
        self.assertEqual((st_c, pct_c), ("Completed", 100.0))

        # 7. delete_on_complete=True MUST preserve Failed/Unknown cards & DE labels + allowed_mentions
        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            mgr = LiveCardManager(DiscordLiveTransport(url, allow_loopback_http=True), delete_on_complete=True, lang="de", banners_enabled=False)
            mgr.sync(slots_to_card_items({"slots": [{"nzo_id": "nf1", "filename": "Demo.Movie.2025.1080p", "percentage": "75", "status": "Downloading"}]}), now=10.0, apply_actions=True)
            r_fail = mgr.sync(
                [],
                now=40.0,
                apply_actions=True,
                sab_queue_available=True,
                arr_queues={"radarr": [{"downloadId": "nf1", "trackedDownloadStatus": "error", "trackedDownloadState": "importBlocked"}]},
            )
            self.assertEqual(r_fail["actions"][0]["op"], "failed")
            self.assertEqual(len(mgr.export()), 1)
            body = state.calls[-1][2]
            self.assertEqual(body["allowed_mentions"], {"parse": []})
            self.assertIn("Fehlgeschlagen", body["embeds"][0]["description"])
            self.assertNotIn("indexing", body["embeds"][0]["description"].lower())
            # Dedup: repeated failed cycle emits zero extra PATCH calls
            calls_before = len(state.calls)
            r_dup = mgr.sync(
                [],
                now=70.0,
                apply_actions=True,
                sab_queue_available=True,
                arr_queues={"radarr": [{"downloadId": "nf1", "trackedDownloadStatus": "error", "trackedDownloadState": "importBlocked"}]},
            )
            self.assertEqual(r_dup["actions"], [])
            self.assertEqual(len(state.calls), calls_before)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_media_sync_daemon_passes_queue_health_history_and_arr_queues(self) -> None:
        import tempfile
        import media_sync as ms_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            media_dir = root / "media"
            data_dir.mkdir()
            media_dir.mkdir()
            (data_dir / ".mount_ok").write_text("", encoding="utf-8")
            (media_dir / ".mount_ok").write_text("", encoding="utf-8")

            s = SyncSettings(
                data_dir=str(data_dir),
                media_dir=str(media_dir),
                require_separate_device=False,
                state_file=str(data_dir / "state.json"),
                heartbeat_file=str(root / "hb"),
                dry_run=False,
                live_cards_enabled=True,
                radarr_url="http://radarr.invalid:7878",
                radarr_key="dummy-radarr",
                sabnzbd_url="http://sabnzbd.invalid:8080",
                sabnzbd_key="dummy-sab",
                notify_webhook_url="http://127.0.0.1:9/api/webhooks/1/tok",
            )
            daemon = ms_mod.MediaSyncRuntime(s, apply=False)
            daemon.sab.get_misc_config = lambda: None  # type: ignore[method-assign]
            daemon.live_cards.load({"sab:z99": {"message_id": "msg99", "title": "Synth Movie", "stage": "downloading", "last_pct": 88.0, "updated_at": 1.0}})

            # SAB queue API down -> Unknown (never Completed)
            daemon.sab.queue = lambda: None  # type: ignore[method-assign]
            daemon.sab.history = lambda limit=25: []  # type: ignore[method-assign]
            daemon.radarr.queue = lambda: []  # type: ignore[method-assign]
            out_down = daemon.run_cycle(force_all=False)
            self.assertEqual(out_down["tasks"]["live_cards"]["actions"][0]["op"], "unknown")

            # SAB queue ok, Radarr failed import -> Failed (never Completed/Indexing)
            daemon.sab.queue = lambda: {"slots": []}  # type: ignore[method-assign]
            daemon.sab.history = lambda limit=25: [{"nzo_id": "z99", "status": "Completed"}]  # type: ignore[method-assign]
            daemon.radarr.queue = lambda: [{"downloadId": "z99", "trackedDownloadStatus": "error", "trackedDownloadState": "importBlocked"}]  # type: ignore[method-assign]
            out_fail = daemon.run_cycle(force_all=False)
            self.assertEqual(out_fail["tasks"]["live_cards"]["actions"][0]["op"], "failed")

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

    def test_visual_embed_hierarchy_truncation_fields_and_block_bar(self) -> None:
        from toolkit.sync_cards import (
            build_event_card,
            card_to_webhook_payload,
            format_size_mb,
            render_progress_bar,
            truncate_card_title,
        )
        from toolkit.notify import build_payload

        # ASCII default preserved; block and slim styles supported
        self.assertEqual(render_progress_bar(50.0), "######------")
        self.assertEqual(render_progress_bar(50.0, length=10, style="block"), "█████░░░░░")
        self.assertEqual(render_progress_bar(50.0, length=12, style="slim"), "▰▰▰▰▰▰▱▱▱▱▱▱")
        self.assertEqual(format_size_mb(2048.0), "2.00 GiB")
        self.assertEqual(format_size_mb(2048.0, lang="de"), "2,00 GiB")

        long_t = "The Remarkably Extended Synthetic Documentary Series About Historical Cartography And Navigation (2025)"
        capped = truncate_card_title(long_t, max_len=64)
        self.assertLessEqual(len(capped), 64)
        self.assertTrue(capped.endswith("…"))

        dl_en = build_live_embed_payload(
            title=long_t,
            stage="Downloading",
            progress_pct=64.0,
            size_mb=2048.0,
            eta="0:12:30",
            quality="1080p / HEVC",
            poster_url="https://attacker.invalid/bad.png",
            resolve_poster_dns=False,
            lang="en",
        )
        emb = dl_en["embeds"][0]
        self.assertEqual(dl_en["allowed_mentions"], {"parse": []})
        self.assertEqual(emb["author"]["name"], "● LIVE")
        self.assertIn("▰", emb["description"])
        self.assertIn("2.00 GiB  ·  1080p / HEVC  ·  ETA 0:12:30", emb["description"])
        self.assertNotIn("thumbnail", emb)
        self.assertNotIn("fields", emb)
        self.assertEqual(emb["color"], 0x22C5DC)

        fail_de = build_live_embed_payload(
            title="Signal Drift (2025)",
            stage="Failed",
            progress_pct=0.0,
            detail="Import fehlgeschlagen.",
            lang="de",
        )
        femb = fail_de["embeds"][0]
        self.assertEqual(femb["color"], 0xF05264)
        self.assertEqual(femb["author"]["name"], "✕ PRÜFUNG NÖTIG")
        self.assertNotIn("▱", femb["description"])
        self.assertIn("> Import fehlgeschlagen.", femb["description"])
        self.assertEqual([f["name"] for f in femb["fields"]], ["Hinweis"])
        self.assertFalse(femb["fields"][0]["inline"])

        # Status/event card and notify.build_payload share consistent structure + guard
        ev = build_event_card(
            "queue_issue",
            "Queue Check api_key=SHOULD_NOT_LEAK",
            ["Item: Sample Film", "Status: stuck_deadman", "Review locally."],
            severity="warn",
        )
        ev_d = card_to_webhook_payload(ev, notify_format="discord", source="media-sync", lang="de")
        self.assertEqual(ev_d["allowed_mentions"], {"parse": []})
        self.assertNotIn("SHOULD_NOT_LEAK", json.dumps(ev_d))
        self.assertIn("WARNUNG", ev_d["embeds"][0]["author"]["name"])
        self.assertEqual(ev_d["embeds"][0]["color"], 0xF89544)
        self.assertTrue(len(ev_d["embeds"][0].get("fields", [])) >= 2)
        self.assertNotIn("Sample Film", ev_d["embeds"][0].get("description", ""))
        ntf_d = build_payload("Notice", ["Key: Value", "Check locally."], severity="error", notify_format="discord", lang="en")
        self.assertEqual(ntf_d["embeds"][0]["color"], 0xF05264)
        self.assertIn("ACTION NEEDED", ntf_d["embeds"][0]["author"]["name"])
        self.assertNotIn("Key: Value", ntf_d["embeds"][0].get("description", ""))

    def test_mac_discord_regression_fixes_no_dup_de_comma_and_balanced_panorama(self) -> None:
        from toolkit.notify import build_payload
        from toolkit.sync_cards import build_event_card, card_to_webhook_payload, normalize_discord_card_style
        from toolkit.sync_live_cards import build_panorama_embed_payload, classify_terminal_card_state

        # Style selector validation & safe defaults (never enables webhooks/live cards/posters)
        self.assertEqual(SyncSettings().discord_card_style, "modern")
        self.assertEqual(normalize_discord_card_style(None), "modern")
        self.assertEqual(normalize_discord_card_style("CLASSIC"), "classic")
        with self.assertRaises(ValueError):
            normalize_discord_card_style("neon")
        bad_cfg = SyncSettings(discord_card_style="neon")
        self.assertTrue(any("DISCORD_CARD_STYLE" in e for e in bad_cfg.validate()))
        cls_cfg = SyncSettings(discord_card_style="classic")
        self.assertEqual(cls_cfg.validate(), [])
        self.assertEqual(cls_cfg.notify_format, "generic")
        self.assertFalse(cls_cfg.live_cards_enabled)
        self.assertTrue(cls_cfg.live_cards_minimize_data)

        # Short 3-KV status card stays balanced on one inline row (<=32 chars each).
        ev3 = build_event_card(
            "queue_issue",
            "Queue Check",
            ["Item: Sample Archive Movie (2025)", "Classification: stuck_deadman", "Elapsed: 45 min"],
            severity="warn",
        )
        ev3_emb = card_to_webhook_payload(ev3, notify_format="discord", source="media-sync", lang="en")["embeds"][0]
        self.assertNotIn("description", ev3_emb)
        self.assertTrue(all(f["inline"] for f in ev3_emb["fields"]))

        # Verify ALL 6 Mac Discord fixes in BOTH 'modern' (default) and 'classic' (opt-in)
        for style in ("modern", "classic"):
            with self.subTest(card_style=style):
                # 1. notify EN error with 3 KV lines & long values: zero description duplication, full-width rows
                err = build_payload(
                    "Radarr Import Failed",
                    [
                        "Service: radarr",
                        "Reason: Import blocked due to unreadable mount target",
                        "Action: Verify local container health and queue status",
                    ],
                    severity="error",
                    notify_format="discord",
                    lang="en",
                    card_style=style,
                )
                e_emb = err["embeds"][0]
                self.assertNotIn("description", e_emb)
                self.assertEqual(len(e_emb["fields"]), 3)
                self.assertTrue(all(not f["inline"] for f in e_emb["fields"]))
                self.assertEqual(e_emb["color"], 0xF05264 if style == "modern" else 0xEF4444)

                # 2. Live card repeats stage and percentage EXACTLY once; Unknown repeats EXACTLY once
                dl = build_live_embed_payload(
                    title="Doc (2025)",
                    stage="Downloading",
                    progress_pct=64.0,
                    size_mb=2048.0,
                    eta="0:12:30",
                    quality="1080p / HEVC",
                    lang="en",
                    card_style=style,
                )["embeds"][0]
                dl_blob = json.dumps(dl)
                self.assertEqual(dl_blob.lower().count("downloading"), 1)
                self.assertEqual(dl_blob.count("64%"), 1)
                self.assertIn("▰" if style == "modern" else "█", dl["description"])
                if style == "modern":
                    self.assertNotIn("fields", dl)
                else:
                    self.assertEqual([f["name"] for f in dl["fields"]], ["Stage", "ETA", "Format"])

                unk = build_live_embed_payload(
                    title="Study (2023)",
                    stage="Unknown",
                    progress_pct=64.0,
                    detail="Queue API unavailable.",
                    lang="en",
                    card_style=style,
                )["embeds"][0]
                unk_blob = json.dumps(unk)
                self.assertEqual(unk_blob.lower().count("unknown"), 1)
                self.assertEqual(unk_blob.count("64%"), 1)
                self.assertIn("Next Step", [f["name"] for f in unk["fields"]])

                # 3. DE importing says "Import läuft" (never "Importiert") and uses DE decimal comma
                imp_de = build_live_embed_payload(
                    title="Alpine Archive S01E03",
                    stage="Importing",
                    progress_pct=100.0,
                    size_mb=1480.0,
                    quality="1080p / H.264",
                    lang="de",
                    card_style=style,
                )["embeds"][0]
                imp_blob = json.dumps(imp_de, ensure_ascii=False)
                self.assertIn("Import läuft", imp_blob)
                self.assertNotIn("importiert", imp_blob.lower())
                self.assertIn("1,45 GiB", imp_de["description"])
                self.assertEqual(imp_de["color"], 0xA78BFA if style == "modern" else 0xF97316)

                # 4 & 5. Panorama 5 statuses use balanced single summary line (zero 3+2 fields) & DE decimal comma
                pano_de = build_panorama_embed_payload(
                    [
                        {"title": "Doc One (2025)", "stage": "Downloading", "progress_pct": 64.0, "size_mb": 2048.0},
                        {"title": "Series S01E02", "stage": "Importing", "progress_pct": 100.0, "size_mb": 1480.0},
                        {"title": "Fail Item", "stage": "Failed", "progress_pct": 0.0},
                        {"title": "Unknown Item", "stage": "Unknown", "progress_pct": 40.0},
                        {"title": "Done Item", "stage": "Completed", "progress_pct": 100.0, "size_mb": 3240.0},
                    ],
                    lang="de",
                    card_style=style,
                )["embeds"][0]
                self.assertNotIn("fields", pano_de)
                sep = "  ·  " if style == "modern" else " · "
                expected_sum = sep.join(
                    ["**1** Aktiv", "**1** Import", "**1** Fertig", "**1** Fehler", "**1** Unbekannt"]
                )
                self.assertIn(expected_sum, pano_de["description"])
                self.assertIn("2,00 GiB", pano_de["description"])
                self.assertIn("1,45 GiB", pano_de["description"])
                self.assertIn("3,16 GiB", pano_de["description"])
                self.assertIn("Import läuft", pano_de["description"])
                self.assertIn("▰" if style == "modern" else "█", pano_de["description"])

        st, _, det = classify_terminal_card_state(
            "sab:n1",
            {"title": "Alpine Archive S01E03", "last_pct": 99.0},
            sab_queue_available=True,
            arr_queues={"radarr": [{"downloadId": "n1", "trackedDownloadState": "importing"}]},
            lang="de",
        )
        self.assertEqual(st, "Importing")
        self.assertNotIn("import läuft", det.lower())

    def test_panorama_embed_counts_severity_color_and_guards(self) -> None:
        from toolkit.sync_live_cards import build_panorama_embed_payload

        pano_en = build_panorama_embed_payload(
            [
                {"title": "Doc One (2025)", "stage": "Downloading", "progress_pct": 64.0, "size_mb": 2048.0},
                {"title": "Series S01E02", "stage": "Importing", "progress_pct": 100.0},
                {"title": "Fail Item token=SECRET_XYZ", "stage": "Failed", "progress_pct": 0.0},
                {"title": "Unknown Item", "stage": "Unknown", "progress_pct": 40.0},
                {"title": "Done Item", "stage": "Completed", "progress_pct": 100.0},
            ],
            poster_url="http://127.0.0.1/blocked.png",
            resolve_poster_dns=False,
            max_items=3,
            lang="en",
        )
        raw = json.dumps(pano_en)
        self.assertNotIn("SECRET_XYZ", raw)
        self.assertEqual(pano_en["allowed_mentions"], {"parse": []})
        emb = pano_en["embeds"][0]
        self.assertNotIn("thumbnail", emb)
        self.assertNotIn("fields", emb)
        # Highest severity (failed) sets coral accent bar
        self.assertEqual(emb["color"], 0xF05264)
        self.assertEqual(emb["author"]["name"], "✕ PANORAMA")
        self.assertIn("… and 2 more items", emb["description"])
        self.assertIn("▰", emb["description"])
        self.assertIn("**1** Active  ·  **1** Importing  ·  **1** Done  ·  **1** Failed  ·  **1** Unknown", emb["description"])

        pano_empty_de = build_panorama_embed_payload([], lang="de")
        self.assertIn("keine aktiven", pano_empty_de["embeds"][0]["description"].lower())
        self.assertEqual(pano_empty_de["embeds"][0]["color"], 0x8292A8)


if __name__ == "__main__":
    unittest.main()
