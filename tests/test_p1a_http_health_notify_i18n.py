"""Regression tests for P1-A: HTTP safety, ServiceHealth alerts, CardTracker TTL, and MEDIA_SYNC_LANG."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import media_sync  # noqa: E402
from toolkit import notify as notify_mod  # noqa: E402
from toolkit import sync_banners  # noqa: E402
from toolkit.http_client import HttpClient, ServiceHealth, parse_retry_after  # noqa: E402
from toolkit.sync_cards import CardTracker  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_live_cards import DiscordLiveTransport  # noqa: E402

SYNTH_SECRET = "SYNTH_P1A_TOKEN_SECRET_445566"


def _start_server(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class TestP1AHttpSafety(unittest.TestCase):
    def test_http_client_defaults_no_redirect_no_proxy_and_blocks_token_leak(self) -> None:
        sig = inspect.signature(HttpClient.request)
        self.assertIs(sig.parameters["allow_redirects"].default, False)
        self.assertIs(sig.parameters["disable_proxy"].default, True)

        target_hits: list[str] = []

        class _TargetHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                target_hits.append(self.headers.get("X-Api-Key") or "")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"leaked": true}')

            def log_message(self, *_a):
                pass

        tgt_srv, tgt_url = _start_server(_TargetHandler)

        class _RedirHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"{tgt_url}/capture")
                self.end_headers()

            def log_message(self, *_a):
                pass

        redir_srv, redir_url = _start_server(_RedirHandler)
        try:
            with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
                sh = ServiceHealth(("radarr",))
                hc = HttpClient(health=sh)
                status, payload, err = hc.request(
                    "GET",
                    f"{redir_url}/api/v3/movie?apikey={SYNTH_SECRET}",
                    headers={"X-Api-Key": SYNTH_SECRET},
                    service="radarr",
                    max_retries=0,
                )
            self.assertEqual(status, 302)
            self.assertIsNone(payload)
            self.assertIsNotNone(err)
            self.assertNotIn(SYNTH_SECRET, err or "")
            self.assertEqual(target_hits, [])
        finally:
            redir_srv.shutdown()
            redir_srv.server_close()
            tgt_srv.shutdown()
            tgt_srv.server_close()

    def test_retry_after_clamped_and_post_not_retried_on_read_timeout(self) -> None:
        self.assertEqual(parse_retry_after("999", default=1.0, min_sec=0.0, max_sec=15.0), 15.0)
        self.assertEqual(parse_retry_after("-5", default=1.0, min_sec=0.0, max_sec=15.0), 0.0)
        self.assertEqual(parse_retry_after("nan", default=2.5, min_sec=0.0, max_sec=15.0), 2.5)
        self.assertEqual(parse_retry_after("inf", default=2.5, min_sec=0.0, max_sec=15.0), 2.5)
        self.assertEqual(
            parse_retry_after("2", default=1.0, min_sec=1.0, max_sec=60.0, body_retry_after=12.5),
            12.5,
        )
        self.assertEqual(
            parse_retry_after("120", default=1.0, min_sec=1.0, max_sec=60.0, body_retry_after=999),
            60.0,
        )

        # GET 429 retries and clamps Retry-After; POST read timeout does NOT retry!
        get_hits = [0]
        post_hits = [0]

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                get_hits[0] += 1
                if get_hits[0] == 1:
                    self.send_response(429)
                    self.send_header("retry-after", "999")
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def do_POST(self):
                post_hits[0] += 1
                time.sleep(0.3)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def log_message(self, *_a):
                pass

        srv, url = _start_server(_Handler)
        sleeps: list[float] = []
        try:
            hc = HttpClient(sleep_fn=sleeps.append)
            st, body, err = hc.request("GET", f"{url}/items", max_retries=2)
            self.assertEqual(st, 200)
            self.assertEqual(body, {"ok": True})
            self.assertIsNone(err)
            self.assertEqual(sleeps, [15.0])

            st_p, body_p, err_p = hc.request("POST", f"{url}/cmd", data={"a": 1}, timeout=0.05, max_retries=3)
            self.assertIsNone(st_p)
            self.assertIsNone(body_p)
            self.assertIsNotNone(err_p)
            self.assertEqual(post_hits[0], 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_api_client_marks_unhealthy_on_http_200_invalid_json_and_404_neutral(self) -> None:
        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/missing":
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"not-valid-json")

            def log_message(self, *_a):
                pass

        srv, url = _start_server(_Handler)
        try:
            sh = ServiceHealth(("radarr",))
            hc = HttpClient(health=sh)
            for _ in range(5):
                st404, _b, _e = hc.request("GET", f"{url}/missing", service="radarr", max_retries=0)
                self.assertEqual(st404, 404)
            self.assertTrue(sh.is_healthy("radarr"))
            self.assertEqual(sh._state["radarr"]["consecutive_errors"], 0)

            for _ in range(3):
                st200, b200, err200 = hc.request("GET", f"{url}/badjson", service="radarr", max_retries=0)
                self.assertEqual(st200, 200)
                self.assertIsNone(b200)
                self.assertIn("Invalid JSON", err200 or "")
            self.assertFalse(sh.is_healthy("radarr"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_notifier_discord_live_and_poster_block_redirect_and_proxy_and_handle_429_body(self) -> None:
        target_hits: list[str] = []

        class _TargetHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                target_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_a):
                pass

        tgt_srv, tgt_url = _start_server(_TargetHandler)

        class _HookHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path.startswith("/redir"):
                    self.send_response(302)
                    self.send_header("Location", f"{tgt_url}/stolen")
                    self.end_headers()
                    return
                if self.path.startswith("/limit"):
                    self.send_response(429)
                    self.send_header("retry-after", "2")
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"retry_after": 12.5}')
                    return
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_a):
                pass

        hook_srv, hook_url = _start_server(_HookHandler)
        try:
            with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
                ok_redir, reason_redir = notify_mod.WebhookNotifier(
                    f"{hook_url}/redir/api/webhooks/1/{SYNTH_SECRET}",
                    notify_format="generic",
                ).send("Alert", ["line"])
                self.assertFalse(ok_redir)
                self.assertEqual(reason_redir, "redirect_rejected")
                self.assertEqual(target_hits, [])

                now_box = [100.0]
                notifier = notify_mod.WebhookNotifier(
                    f"{hook_url}/limit/api/webhooks/1/{SYNTH_SECRET}",
                    notify_format="generic",
                )
                ok_lim, reason_lim = notifier.send("Alert", ["line"])
                self.assertFalse(ok_lim)
                self.assertEqual(reason_lim, "http_429")
                self.assertGreaterEqual(notifier._cooldown_until - time.monotonic(), 10.0)

                transport = DiscordLiveTransport(
                    f"{hook_url}/limit/api/webhooks/1/{SYNTH_SECRET}",
                    allow_loopback_http=True,
                    time_fn=lambda: now_box[0],
                )
                st, _p, err = transport._request("POST", transport.webhook_url, {"content": "x"})
                self.assertEqual(st, 429)
                self.assertEqual(err, "http_429")
                self.assertAlmostEqual(transport._cooldown_until, 112.5, delta=0.1)

                # Confirm poster opener includes ProxyHandler({}) and _NoRedirectHandler
                with mock.patch.object(sync_banners.urllib.request, "build_opener") as m_opener:
                    m_inst = mock.Mock()
                    m_inst.open.side_effect = OSError("stop")
                    m_opener.return_value = m_inst
                    sync_banners.fetch_safe_artwork_bytes(
                        "https://image.tmdb.org/t/p/w500/example.jpg",
                        allowed_hosts=frozenset({"image.tmdb.org"}),
                        resolve_dns=True,
                        resolver_fn=lambda _h: ["93.184.216.34"],
                    )
                    handler_types = {type(arg).__name__ for arg in m_opener.call_args.args}
                    self.assertIn("ProxyHandler", handler_types)
                    self.assertIn("_NoRedirectHandler", handler_types)
        finally:
            hook_srv.shutdown()
            hook_srv.server_close()
            tgt_srv.shutdown()
            tgt_srv.server_close()


class TestP1AServiceHealthAndCardTracker(unittest.TestCase):
    def test_service_health_half_open_recovery_retry_cap_and_no_recursion(self) -> None:
        now = [100.0]
        events: list[tuple[str, bool, int]] = []
        fail_next = [True]
        holder: dict[str, ServiceHealth] = {}

        def _cb(svc: str, recovered: bool, errs: int) -> bool:
            events.append((svc, recovered, errs))
            # Attempt recursive health record from inside alert callback -> MUST be ignored!
            holder["sh"].record(svc, False)
            if fail_next[0]:
                return False
            return True

        sh = ServiceHealth(
            ("radarr",),
            alert_threshold=2,
            on_alert=_cb,
            recovery_sec=60.0,
            max_alert_retries=2,
            alert_retry_cooldown_sec=30.0,
            time_fn=lambda: now[0],
        )
        holder["sh"] = sh

        # Failed webhook -> alerted MUST stay False, NO spam during cooldown, bounded retries
        sh.record("radarr", False)
        self.assertEqual(events, [])
        sh.record("radarr", False)
        self.assertEqual(events, [("radarr", False, 2)])
        self.assertFalse(sh._state["radarr"]["alerted"])
        sh.record("radarr", False)
        self.assertEqual(len(events), 1)
        self.assertFalse(sh.is_healthy("radarr"))

        # Half-open recovery after recovery_sec
        now[0] += 60.0
        self.assertTrue(sh.is_healthy("radarr"))

        # Recovery before any successful down-alert MUST NOT emit fake recovery alert
        sh.record("radarr", True)
        self.assertEqual(len(events), 1)

        # Now let alert succeed -> alerted=True, recovery emits once
        fail_next[0] = False
        sh.record("radarr", False)
        sh.record("radarr", False)
        self.assertTrue(sh._state["radarr"]["alerted"])
        sh.record("radarr", True)
        self.assertEqual(events[-1], ("radarr", True, 0))
        self.assertFalse(sh._state["radarr"]["alerted"])

        # Bounded retry cap when webhook stays broken
        fail_next[0] = True
        now[0] += 100.0
        sh.record("radarr", False)
        sh.record("radarr", False)
        c1 = len(events)
        now[0] += 35.0
        sh.record("radarr", False)
        self.assertEqual(len(events), c1 + 1)
        now[0] += 500.0
        sh.record("radarr", False)
        self.assertEqual(len(events), c1 + 1)  # max_alert_retries=2 reached

    def test_media_sync_wires_health_alert_opt_in_and_redacts_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / ".mount_ok").write_text("ok\n", encoding="utf-8")

            # Threshold=0 (default): 0 alerts
            s_off = SyncSettings(
                data_dir=str(d), media_dir=str(d), require_separate_device=False,
                state_file=str(d / "st0.json"), heartbeat_file=str(d / "hb0"),
                service_alert_fail_threshold=0,
                notify_webhook_url=f"http://127.0.0.1:9/api/webhooks/1/{SYNTH_SECRET}",
                dry_run=False,
            )
            rt_off = media_sync.MediaSyncRuntime(s_off, apply=True)
            rt_off.health.record("radarr", False)
            rt_off.health.record("radarr", False)
            self.assertEqual(rt_off._pending_health_events, [])

            # Failed webhook in apply mode leaves alerted=False and logs redacted error
            received: list[dict] = []
            mode = ["fail"]

            class _Hook(BaseHTTPRequestHandler):
                def do_POST(self):
                    ln = int(self.headers.get("Content-Length") or "0")
                    body = self.rfile.read(ln)
                    if mode[0] == "fail":
                        self.send_response(500)
                        self.end_headers()
                        return
                    received.append(json.loads(body.decode("utf-8")) if self.headers.get("Content-Type", "").startswith("application/json") else {"raw": True})
                    self.send_response(204)
                    self.end_headers()

                def log_message(self, *_a):
                    pass

            srv, url = _start_server(_Hook)
            try:
                s_on = SyncSettings(
                    data_dir=str(d), media_dir=str(d), require_separate_device=False,
                    state_file=str(d / "st1.json"), heartbeat_file=str(d / "hb1"),
                    service_alert_fail_threshold=2,
                    notify_webhook_url=f"{url}/api/webhooks/1/{SYNTH_SECRET}",
                    notify_format="generic",
                    lang="de",
                    dry_run=False,
                )
                rt_on = media_sync.MediaSyncRuntime(s_on, apply=True)
                rt_on.health.record("radarr", False)
                rt_on.health.record("radarr", False)
                self.assertFalse(rt_on.health._state["radarr"]["alerted"])
                self.assertTrue(rt_on._pending_health_errors)
                self.assertNotIn(SYNTH_SECRET, "\n".join(rt_on._pending_health_errors))

                # Retry after cooldown succeeds -> German alert sent, alerted=True
                mode[0] = "ok"
                rt_on.health._state["radarr"]["alert_retry_at"] = 0.0
                rt_on.health.record("radarr", False)
                self.assertTrue(rt_on.health._state["radarr"]["alerted"])
                self.assertEqual(len(received), 1)
                self.assertIn("nicht erreichbar", received[0]["title"])
                self.assertNotIn(SYNTH_SECRET, json.dumps(received[0]))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_dedup_ttl_override_preserves_unrelated_600s_keys(self) -> None:
        ct = CardTracker(dedup_ttl_sec=600.0)
        self.assertTrue(ct.should_emit("foreign:600s", now=1000.0))
        self.assertTrue(ct.should_emit("short:60s", now=1000.0, ttl_override=60.0))
        # At t=1120s, short key can re-emit, while foreign 600s key MUST survive and stay suppressed!
        self.assertTrue(ct.should_emit("short:60s", now=1120.0, ttl_override=60.0))
        self.assertFalse(ct.should_emit("foreign:600s", now=1120.0))
        self.assertEqual(ct.dedup_ttl_sec, 600.0)


class TestP1AMediaSyncLang(unittest.TestCase):
    def test_media_sync_lang_env_fallback_validation_and_daemon_wiring(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            s_def = SyncSettings.from_env()
            self.assertEqual(s_def.lang, "en")
            self.assertEqual(s_def.validate(), [])

        with mock.patch.dict(os.environ, {"NOTIFY_LANG": "de"}, clear=True):
            self.assertEqual(SyncSettings.from_env().lang, "de")

        with mock.patch.dict(os.environ, {"MEDIA_SYNC_LANG": "en", "NOTIFY_LANG": "de"}, clear=True):
            self.assertEqual(SyncSettings.from_env().lang, "en")

        with mock.patch.dict(os.environ, {"MEDIA_SYNC_LANG": "fr"}, clear=True):
            s_bad = SyncSettings.from_env()
            self.assertTrue(any("MEDIA_SYNC_LANG" in e for e in s_bad.validate()))

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / ".mount_ok").write_text("ok\n", encoding="utf-8")
            sent_banners: list[str] = []

            class _Hook(BaseHTTPRequestHandler):
                def do_POST(self):
                    ln = int(self.headers.get("Content-Length") or "0")
                    body = self.rfile.read(ln).decode("utf-8", errors="ignore")
                    sent_banners.append(body)
                    self.send_response(204)
                    self.end_headers()

                def log_message(self, *_a):
                    pass

            srv, url = _start_server(_Hook)
            try:
                s_de = SyncSettings(
                    data_dir=str(d), media_dir=str(d), require_separate_device=False,
                    state_file=str(d / "st.json"), heartbeat_file=str(d / "hb"),
                    notify_webhook_url=f"{url}/api/webhooks/1/{SYNTH_SECRET}",
                    notify_format="discord",
                    discord_card_style="modern",
                    lang="de",
                    dry_run=False,
                )
                rt = media_sync.MediaSyncRuntime(s_de, apply=True)
                self.assertEqual(rt.notifier.lang, "de")
                self.assertEqual(rt.live_cards.lang, "de")
                self.assertEqual(rt.pipeline_cards.lang, "de")
                with mock.patch("toolkit.sync_banners.render_status_banner", return_value=b"PNG") as m_ban:
                    rt._emit_card("k1", {"kind": "x", "event_type": "STATUS", "severity": "warn", "title": "Test", "lines": ["Hinweis"]}, now=1000.0)
                    self.assertEqual(m_ban.call_args.kwargs["lang"], "de")
                self.assertTrue(sent_banners)
                self.assertIn("Status-Hinweis", sent_banners[0])
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
