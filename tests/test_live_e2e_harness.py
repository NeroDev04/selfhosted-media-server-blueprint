"""Unit tests for Jellyfin 12 first-boot readiness polling in tests/live_e2e_harness.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tests"))

import live_e2e_harness as h  # noqa: E402


class TestLiveE2EHarnessBootPolling(unittest.TestCase):
    def test_503_then_200_recovers_with_bounded_backoff(self) -> None:
        responses = [(503, "starting"), (503, "migrating"), (200, '{"ready":true}')]
        calls = []
        sleeps: list[float] = []
        clock = [0.0]

        def fake_http(method: str, url: str, **_kw):
            calls.append((method, url))
            return responses.pop(0)

        def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            clock[0] += sec

        code, body = h._wait_endpoint_ready(
            "http://jellyfin.invalid:8096/Startup/Configuration",
            http_fn=fake_http,
            attempts=5,
            initial_delay=1.0,
            max_delay=4.0,
            max_total_sec=30.0,
            sleep_fn=fake_sleep,
            monotonic_fn=lambda: clock[0],
        )
        self.assertEqual(code, 200)
        self.assertIn("ready", body)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [1.0, 1.5])

    def test_timeout_on_persistent_503(self) -> None:
        clock = [0.0]

        def fake_http(_m: str, _u: str, **_kw):
            return 503, "still starting"

        def fake_sleep(sec: float) -> None:
            clock[0] += sec

        with self.assertRaises(RuntimeError) as ctx:
            h._wait_endpoint_ready(
                "http://jellyfin.invalid:8096/Startup/Configuration",
                http_fn=fake_http,
                attempts=10,
                initial_delay=2.0,
                max_delay=5.0,
                max_total_sec=5.0,
                sleep_fn=fake_sleep,
                monotonic_fn=lambda: clock[0],
            )
        self.assertIn("last=503", str(ctx.exception))

    def test_non_transient_errors_fail_immediately(self) -> None:
        for bad_code in (401, 403, 404, 500):
            count = [0]

            def fake_http(_m: str, _u: str, _c=bad_code, _cnt=count, **_kw):
                _cnt[0] += 1
                return _c, "error"

            with self.assertRaises(RuntimeError) as ctx:
                h._wait_endpoint_ready(
                    "http://jellyfin.invalid:8096/Startup/Configuration",
                    http_fn=fake_http,
                    attempts=5,
                    initial_delay=1.0,
                    sleep_fn=lambda _s: None,
                    monotonic_fn=lambda: 0.0,
                )
            self.assertEqual(count[0], 1, f"HTTP {bad_code} must not retry")
            self.assertIn(f"HTTP {bad_code}", str(ctx.exception))

    def test_provision_waits_for_startup_configuration_after_health_200(self) -> None:
        startup_hits = [0]

        def fake_http(method: str, url: str, **_kw):
            if url.endswith("/health"):
                return 200, "Healthy"
            if method == "GET" and url.endswith("/Startup/Configuration"):
                startup_hits[0] += 1
                return (503, "warming") if startup_hits[0] == 1 else (200, "{}")
            if method == "POST" and url.endswith("/Startup/Configuration"):
                return 204, ""
            if method == "GET" and url.endswith("/Startup/User"):
                return 200, "{}"
            if method == "POST" and url.endswith("/Startup/User"):
                return 204, ""
            if method == "POST" and url.endswith("/Startup/RemoteAccess"):
                return 204, ""
            if method == "POST" and url.endswith("/Startup/Complete"):
                return 204, ""
            if method == "POST" and url.endswith("/Users/AuthenticateByName"):
                return 200, json.dumps({"AccessToken": "sess-tok"})
            if method == "POST" and "/Auth/Keys?" in url:
                return 204, ""
            if method == "GET" and url.endswith("/Auth/Keys"):
                return 200, json.dumps({"Items": [{"AppName": "blueprint-e2e", "AccessToken": "disp-key-1"}]})
            return 404, ""

        key = h._provision_jellyfin_apikey(
            "http://jellyfin.invalid:8096",
            http_fn=fake_http,
            sleep_fn=lambda _s: None,
            monotonic_fn=lambda: 0.0,
        )
        self.assertEqual(key, "disp-key-1")
        self.assertEqual(startup_hits[0], 2)


if __name__ == "__main__":
    unittest.main()
