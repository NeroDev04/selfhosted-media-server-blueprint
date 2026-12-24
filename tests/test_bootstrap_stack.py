"""Isolated tests for scripts/bootstrap_stack.py using a synthetic local HTTP server."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import bootstrap_stack  # noqa: E402


class _FakeArrState:
    def __init__(self) -> None:
        self.roots: list[dict] = []
        self.tags: list[dict] = []
        self.clients: list[dict] = []
        self.notifs: list[dict] = []
        self.posts: list[tuple[str, dict]] = []


def _start_fake_arr(state: _FakeArrState, expected_key: str) -> tuple[HTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: object) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _auth_ok(self) -> bool:
            return self.headers.get("X-Api-Key") == expected_key

        def do_GET(self) -> None:  # noqa: N802
            if not self._auth_ok():
                self._send(401, {"error": "unauthorized"})
                return
            mapping = {
                "/api/v3/rootfolder": state.roots,
                "/api/v3/tag": state.tags,
                "/api/v3/downloadclient": state.clients,
                "/api/v3/notification": state.notifs,
            }
            if self.path in mapping:
                self._send(200, mapping[self.path])
            else:
                self._send(404, {})

        def do_POST(self) -> None:  # noqa: N802
            if not self._auth_ok():
                self._send(401, {"error": "unauthorized"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            state.posts.append((self.path, body))
            if self.path == "/api/v3/rootfolder":
                state.roots.append(body)
            elif self.path == "/api/v3/tag":
                state.tags.append({"id": len(state.tags) + 1, **body})
            elif self.path == "/api/v3/downloadclient":
                state.clients.append(body)
            elif self.path == "/api/v3/notification":
                state.notifs.append(body)
            self._send(201, body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


class BootstrapStackTests(unittest.TestCase):
    def test_dry_run_apply_idempotency_and_no_secret_echo(self) -> None:
        state = _FakeArrState()
        radarr_key = "synth-radarr-secret-123"
        sab_key = "synth-sab-secret-456"
        jf_key = "synth-jf-secret-789"
        srv, url = _start_fake_arr(state, radarr_key)
        try:
            env = {
                "RADARR_URL": url,
                "RADARR_API_KEY": radarr_key,
                "SABNZBD_URL": "http://sabnzbd:8080",
                "SABNZBD_API_KEY": sab_key,
                "JELLYFIN_URL": "http://jellyfin:8096",
                "JELLYFIN_API_KEY": jf_key,
            }
            # 1. Dry-run makes zero POST calls and echoes no secrets
            dry = bootstrap_stack.run_bootstrap(env, apply=False)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(state.posts, [])
            dry_text = json.dumps(dry)
            for secret in (radarr_key, sab_key, jf_key):
                self.assertNotIn(secret, dry_text)
            planned = [a for a in dry["actions"] if a["status"] == "planned"]
            self.assertEqual(len(planned), 6)  # root + 3 tags + sab + jellyfin

            # 2. Apply creates missing items once
            app = bootstrap_stack.run_bootstrap(env, apply=True)
            self.assertTrue(app["ok"])
            self.assertFalse(app["dry_run"])
            self.assertEqual(len(state.posts), 6)
            for secret in (radarr_key, sab_key, jf_key):
                self.assertNotIn(secret, json.dumps(app))

            # 3. Re-running apply is fully idempotent (0 new POSTs)
            again = bootstrap_stack.run_bootstrap(env, apply=True)
            self.assertTrue(again["ok"])
            self.assertEqual(len(state.posts), 6)
            radarr_statuses = {a["status"] for a in again["actions"] if a["service"] == "radarr"}
            self.assertEqual(radarr_statuses, {"exists"})
        finally:
            srv.shutdown()
            srv.server_close()

    def test_auth_failure_isolated_and_fail_closed(self) -> None:
        state = _FakeArrState()
        srv, url = _start_fake_arr(state, "expected-key")
        try:
            res = bootstrap_stack.run_bootstrap({"RADARR_URL": url, "RADARR_API_KEY": "wrong-key"}, apply=True)
            self.assertFalse(res["ok"])
            self.assertTrue(res["errors"])
            self.assertNotIn("wrong-key", json.dumps(res))
            self.assertEqual(state.posts, [])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
