"""Isolated HTTP/API, security, parity, DE/EN, and non-mutation tests for scripts/web_panel.py."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import web_panel  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402


def _fake_prereqs() -> dict:
    return {
        "schema_version": "1.0.0",
        "host": {
            "os": "Linux",
            "machine": "x86_64",
            "python": "3.12.3",
            "cpu_count": 4,
            "mem_total_mib": 16384,
            "root_free_gib": 100.0,
            "puid": 1000,
            "pgid": 1000,
            "docker_gid": "999",
            "video_gid": "44",
            "render_gid": "109",
            "dri_devices": ["renderD128"],
            "nvidia_device": False,
            "docker_available": True,
            "docker_compose_available": True,
            "ffprobe_available": False,
            "recommended_tier": "balanced",
            "suggested_gpu_overlay": "intel",
        },
        "checks": [
            {"id": "os", "title": "Operating System", "status": "ok", "detail": "Linux (x86_64)", "required": False},
            {"id": "docker", "title": "Docker Engine CLI", "status": "ok", "detail": "docker found on PATH", "required": False},
        ],
    }


class WebPanelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env_file = self.root / ".env"
        self.synth_secret = "SYNTH_SECRET_VALUE_987654"
        self.env_file.write_text(f"JELLYFIN_API_KEY={self.synth_secret}\nBIND_ADDRESS=127.0.0.1\n", encoding="utf-8")
        self.token = "synthetic-panel-token-1234567890"
        self.state = web_panel.PanelState(
            auth_token=self.token,
            repo_root=REPO_ROOT,
            static_dir=SCRIPTS / "web_panel_static",
            env_status_path=self.env_file,
            prereq_fn=_fake_prereqs,
        )
        self.server = web_panel.create_server("127.0.0.1", 0, self.state)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        *,
        body: bytes | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = body.encode("utf-8") if isinstance(body, str) else body
        if raw is not None and "Content-Length" not in hdrs:
            hdrs["Content-Length"] = str(len(raw))
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_hdrs, data

    def _login(self) -> tuple[str, str]:
        st, hdrs, data = self._req(
            "POST",
            "/api/auth/login",
            body=json.dumps({"token": self.token}),
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        self.assertEqual(st, 200, data.decode("utf-8", errors="replace"))
        cookie = hdrs["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        sid_pair = cookie.split(";", 1)[0]
        csrf = json.loads(data)["csrf_token"]
        return sid_pair, csrf

    def test_refuses_non_loopback_bind(self) -> None:
        with self.assertRaises(ValueError):
            web_panel.create_server("0.0.0.0", 0, self.state)
        cp = subprocess.run(
            [sys.executable, str(SCRIPTS / "web_panel.py"), "--host", "0.0.0.0"],
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(cp.returncode, 2)

    def test_static_assets_csp_and_no_external_cdn(self) -> None:
        for path, ctype in (("/", "text/html"), ("/styles.css", "text/css"), ("/app.js", "application/javascript")):
            st, hdrs, data = self._req("GET", path)
            self.assertEqual(st, 200)
            self.assertIn(ctype, hdrs["content-type"])
            csp = hdrs["content-security-policy"]
            self.assertIn("default-src 'self'", csp)
            self.assertNotIn("unsafe-inline", csp)
            self.assertEqual(hdrs["x-content-type-options"], "nosniff")
            self.assertEqual(hdrs["x-frame-options"], "DENY")
            text = data.decode("utf-8")
            self.assertNotIn("https://", text)
            self.assertNotIn("http://", text)

        # Traversal attempts blocked
        st_trav, _, _ = self._req("GET", "/../install.py")
        self.assertEqual(st_trav, 404)

    def test_auth_host_origin_csrf_query_and_payload_guards(self) -> None:
        # Unauthenticated protected APIs -> 401
        for ep in ("/api/status", "/api/schema", "/api/bootstrap", "/api/i18n/de"):
            st, _, _ = self._req("GET", ep)
            self.assertEqual(st, 401, ep)

        # Bad Host header -> 403 (DNS rebinding guard)
        st_host, _, _ = self._req("GET", "/api/health", headers={"Host": "evil.example:8787"})
        self.assertEqual(st_host, 403)

        # Cross-site fetch -> 403
        st_sfs, _, _ = self._req("GET", "/api/health", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st_sfs, 403)

        # Query string secrets -> 400
        st_qs, _, _ = self._req("GET", "/api/status?token=abc")
        self.assertEqual(st_qs, 400)

        # Bad Origin on POST -> 403
        st_orig, _, _ = self._req(
            "POST",
            "/api/auth/login",
            body=json.dumps({"token": self.token}),
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
        )
        self.assertEqual(st_orig, 403)

        # Wrong token -> 401
        st_bad, _, _ = self._req(
            "POST",
            "/api/auth/login",
            body=json.dumps({"token": "wrong-token"}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st_bad, 401)

        cookie, csrf = self._login()

        # Missing CSRF token on cookie-authenticated POST -> 403
        st_nocsrf, _, _ = self._req(
            "POST",
            "/api/validate",
            body=json.dumps({"config": {}}),
            headers={"Content-Type": "application/json", "Cookie": cookie},
        )
        self.assertEqual(st_nocsrf, 403)

        # Wrong Content-Type -> 415
        st_ct, _, _ = self._req(
            "POST",
            "/api/validate",
            body="{}",
            headers={"Content-Type": "text/plain", "Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st_ct, 415)

        # Oversized body -> 413
        big = json.dumps({"pad": "x" * (70 * 1024)})
        st_big, _, _ = self._req(
            "POST",
            "/api/validate",
            body=big,
            headers={"Content-Type": "application/json", "Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st_big, 413)

        # Zero mutation endpoints exist (404 on POST, 405 on PUT/PATCH/DELETE)
        for forbidden in ("/api/apply", "/api/start", "/api/stop", "/api/delete", "/api/update", "/api/shell", "/api/exec"):
            st_f, _, _ = self._req(
                "POST",
                forbidden,
                body="{}",
                headers={"Content-Type": "application/json", "Cookie": cookie, "X-CSRF-Token": csrf},
            )
            self.assertEqual(st_f, 404, forbidden)
        for verb in ("PUT", "PATCH", "DELETE"):
            st_v, _, _ = self._req(verb, "/api/plan", headers={"Cookie": cookie})
            self.assertEqual(st_v, 405, verb)

    def test_status_de_en_schema_plan_parity_and_secret_redaction(self) -> None:
        cookie, csrf = self._login()
        hdrs = {"Content-Type": "application/json", "Cookie": cookie, "X-CSRF-Token": csrf}

        # Status reports existence & count, NEVER secret value or absolute repo path
        st_s, _, data_s = self._req("GET", "/api/status", headers={"Cookie": cookie})
        self.assertEqual(st_s, 200)
        raw_s = data_s.decode("utf-8")
        self.assertNotIn(self.synth_secret, raw_s)
        self.assertNotIn(str(REPO_ROOT), raw_s)
        status = json.loads(raw_s)
        self.assertTrue(status["env_status"]["exists"])
        self.assertEqual(status["env_status"]["configured_secret_count"], 1)
        self.assertEqual(status["mode"], "read_only_plan_only")

        # Schema & i18n endpoints match CLI canonical files verbatim
        st_sc, _, data_sc = self._req("GET", "/api/schema", headers={"Cookie": cookie})
        self.assertEqual(st_sc, 200)
        self.assertEqual(json.loads(data_sc), ic.load_schema())

        st_de, _, data_de = self._req("GET", "/api/i18n/de", headers={"Cookie": cookie})
        self.assertEqual(st_de, 200)
        self.assertEqual(json.loads(data_de)["lang"], "de")

        # Plan parity with installer_core / CLI and strict dry_run=True
        cfg = ic.default_config(ic.load_schema())
        cfg["profiles"] = ["media-management", "usenet", "automation"]
        cfg["overlays"] = ["integrity-hooks"]
        cfg["base"]["mount_guard_require_separate_device"] = False

        st_p, _, data_p = self._req("POST", "/api/plan", body=json.dumps({"config": cfg}), headers=hdrs)
        self.assertEqual(st_p, 200, data_p.decode("utf-8"))
        web_plan = json.loads(data_p)
        cli_plan = ic.build_plan(
            cfg,
            ic.load_schema(),
            env_example=REPO_ROOT / ".env.example",
            env_output=Path("./.env"),
            state_output=Path("./runtime/installer-state.json"),
            host_info=_fake_prereqs()["host"],
            dry_run=True,
        )
        self.assertTrue(web_plan["dry_run"])
        self.assertNotIn("localized", web_plan)
        self.assertEqual(web_plan["compose_command"], cli_plan["compose_command"])
        self.assertEqual(web_plan["env_overrides"], cli_plan["env_overrides"])
        self.assertNotIn(str(REPO_ROOT), data_p.decode("utf-8"))
        self.assertNotIn(self.synth_secret, data_p.decode("utf-8"))

        # DE localization overlay keeps canonical English fields intact while translating next steps & errors
        st_pde, _, data_pde = self._req(
            "POST", "/api/plan", body=json.dumps({"config": cfg, "lang": "de"}), headers=hdrs
        )
        self.assertEqual(st_pde, 200, data_pde.decode("utf-8"))
        plan_de = json.loads(data_pde)
        self.assertEqual(plan_de["manual_next_steps"], cli_plan["manual_next_steps"])
        loc_steps = plan_de["localized"]["manual_next_steps"]
        self.assertEqual(len(loc_steps), len(cli_plan["manual_next_steps"]))
        self.assertIn("Generierte .env prüfen", loc_steps[0])
        self.assertTrue(any("manuell starten:" in s for s in loc_steps))

        # Export returns attachment JSON with zero secrets and no localized wrapper (both config & plan)
        for kind, fname in (("config", "installer-config.json"), ("plan", "installer-plan.json")):
            st_ex, ex_hdrs, data_ex = self._req(
                "POST", "/api/export", body=json.dumps({"kind": kind, "config": cfg}), headers=hdrs
            )
            self.assertEqual(st_ex, 200)
            self.assertIn("application/json", ex_hdrs.get("content-type", ""))
            self.assertIn(f'attachment; filename="{fname}"', ex_hdrs["content-disposition"])
            parsed_ex = json.loads(data_ex)
            self.assertNotIn("localized", parsed_ex)
            self.assertNotIn(self.synth_secret, data_ex.decode("utf-8"))
            self.assertNotIn(str(REPO_ROOT), data_ex.decode("utf-8"))
            if kind == "config":
                self.assertEqual(parsed_ex["profiles"], cfg["profiles"])
            else:
                self.assertEqual(parsed_ex["compose_command"], cli_plan["compose_command"])

        # Frontend static sanity for DE badge refresh and export status feedback
        app_js = (REPO_ROOT / "scripts/web_panel_static/app.js").read_text(encoding="utf-8")
        idx_html = (REPO_ROOT / "scripts/web_panel_static/index.html").read_text(encoding="utf-8")
        self.assertIn("updateValidPill();", app_js)
        self.assertIn('id="export-status"', idx_html)
        self.assertIn("locList(\"manual_next_steps\"", app_js)

        # Secrets submitted inside config rejected (400)
        bad_cfg = {**cfg, "JELLYFIN_API_KEY": "must-reject"}
        st_sec, _, _ = self._req("POST", "/api/plan", body=json.dumps({"config": bad_cfg}), headers=hdrs)
        self.assertEqual(st_sec, 400)

        # Invalid combination caught by /api/validate and localized in /api/plan?lang=de (no mutation)
        bad_combo = ic.default_config(ic.load_schema())
        bad_combo["overlays"] = ["integrity-hooks"]
        st_val, _, data_val = self._req("POST", "/api/validate", body=json.dumps({"config": bad_combo}), headers=hdrs)
        self.assertEqual(st_val, 200)
        self.assertFalse(json.loads(data_val)["valid"])
        st_bad_de, _, data_bad_de = self._req(
            "POST", "/api/plan", body=json.dumps({"config": bad_combo, "lang": "de"}), headers=hdrs
        )
        self.assertEqual(st_bad_de, 200)
        bad_de_errs = json.loads(data_bad_de)["localized"]["errors"]
        self.assertTrue(any("benötigt mindestens eines dieser Profile" in e for e in bad_de_errs))

        # Bearer token works for non-browser API scripts too
        st_b, _, _ = self._req("GET", "/api/status", headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(st_b, 200)

        # Existing .env stays completely untouched
        self.assertEqual(
            self.env_file.read_text(encoding="utf-8"),
            f"JELLYFIN_API_KEY={self.synth_secret}\nBIND_ADDRESS=127.0.0.1\n",
        )


if __name__ == "__main__":
    unittest.main()
