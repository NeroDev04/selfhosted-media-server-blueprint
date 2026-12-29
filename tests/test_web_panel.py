"""Isolated HTTP/API, security, parity, DE/EN, and non-mutation tests for scripts/web_panel.py."""

from __future__ import annotations

import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import bootstrap_stack  # noqa: E402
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

        # Unhashable schema_version must return 400 (never TypeError -> 500)
        for bad_ver in (["1.0.0"], {"v": "1.0.0"}):
            st_bv, _, _ = self._req(
                "POST", "/api/plan", body=json.dumps({"config": {**cfg, "schema_version": bad_ver}}), headers=hdrs
            )
            self.assertEqual(st_bv, 400, bad_ver)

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

        # /favicon.ico returns 204 No Content with security headers and no body
        st_fav, fav_hdrs, fav_body = self._req("GET", "/favicon.ico")
        self.assertEqual(st_fav, 204)
        self.assertEqual(fav_body, b"")
        self.assertNotIn("content-length", fav_hdrs)
        self.assertEqual(fav_hdrs.get("x-content-type-options"), "nosniff")

        # Existing .env stays completely untouched
        self.assertEqual(
            self.env_file.read_text(encoding="utf-8"),
            f"JELLYFIN_API_KEY={self.synth_secret}\nBIND_ADDRESS=127.0.0.1\n",
        )


class WebPanelAuthorizedApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".env.example").write_bytes((REPO_ROOT / ".env.example").read_bytes())
        (self.root / "docker-compose.yml").write_bytes((REPO_ROOT / "docker-compose.yml").read_bytes())
        (self.root / "compose").mkdir()
        self.auth_root = self.root / "runtime"
        self.auth_root.mkdir()
        self.env_out = self.root / ".env"
        self.state_out = self.auth_root / "installer-state.json"
        self.secret = "SYNTH_LOCAL_WEB_APPLY_SECRET_777"
        self.token = "synthetic-apply-token-99999"
        self.compose_calls: list[list[str]] = []

        def fake_runner(argv, **_kw):
            self.compose_calls.append(list(argv))
            if argv[:3] == ["docker", "ps", "-a"]:
                return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")
            if argv[:3] == ["docker", "network", "inspect"]:
                return subprocess.CompletedProcess(args=argv, returncode=1, stdout="", stderr="Error response from daemon: no such network")
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout="27.0.0\n", stderr="")

        self.state = web_panel.PanelState(
            auth_token=self.token,
            repo_root=self.root,
            env_status_path=self.env_out,
            state_output_path=self.state_out,
            authorized_data_root=self.auth_root,
            enable_apply=True,
            nonce_ttl_sec=60.0,
            prereq_fn=_fake_prereqs,
            runner=fake_runner,
            which=lambda _n: "/usr/bin/docker",
        )
        self.server = web_panel.create_server("127.0.0.1", 0, self.state)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: str | None = None, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        if headers:
            hdrs.update(headers)
        if body is not None:
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=body.encode("utf-8") if body is not None else None, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        out_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, out_hdrs, data

    def _login(self) -> dict[str, str]:
        st, hdrs, data = self._req(
            "POST",
            "/api/auth/login",
            body=json.dumps({"token": self.token}),
            headers={"Origin": f"http://127.0.0.1:{self.port}", "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(st, 200)
        cookie = hdrs["set-cookie"].split(";", 1)[0]
        csrf = json.loads(data)["csrf_token"]
        self.assertNotIn("access-control-allow-origin", hdrs)
        return {
            "Cookie": cookie,
            "Origin": f"http://127.0.0.1:{self.port}",
            "Sec-Fetch-Site": "same-origin",
            "X-CSRF-Token": csrf,
        }

    def _cfg(self) -> dict:
        cfg = ic.default_config(self.state.schema)
        cfg["base"]["config_dir"] = str(self.auth_root / "config")
        cfg["base"]["data_root"] = str(self.auth_root / "data")
        cfg["base"]["media_dir"] = str(self.auth_root / "media")
        cfg["base"]["transcode_dir"] = str(self.auth_root / "transcode")
        cfg["base"]["backup_dir"] = str(self.auth_root / "backups")
        cfg["base"]["mount_guard_require_separate_device"] = False
        return cfg

    def test_default_panel_blocks_apply_and_start_routes(self) -> None:
        ro_state = web_panel.PanelState(
            auth_token=self.token,
            repo_root=self.root,
            env_status_path=self.env_out,
            state_output_path=self.state_out,
            authorized_data_root=self.auth_root,
            enable_apply=False,
            prereq_fn=_fake_prereqs,
        )
        ro_srv = web_panel.create_server("127.0.0.1", 0, ro_state)
        ro_port = int(ro_srv.server_address[1])
        t = threading.Thread(target=ro_srv.serve_forever, daemon=True)
        t.start()
        try:
            for ep in ("/api/apply/prepare", "/api/apply", "/api/start/prepare", "/api/start"):
                conn = http.client.HTTPConnection("127.0.0.1", ro_port, timeout=5)
                conn.request(
                    "POST", ep, body=b"{}",
                    headers={"Host": f"127.0.0.1:{ro_port}", "Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
                )
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 404, ep)
                conn.close()
            self.assertFalse(self.env_out.exists())
        finally:
            ro_srv.shutdown()
            ro_srv.server_close()

    def test_apply_start_security_gates_nonces_drift_paths_and_happy_path(self) -> None:
        sess_a = self._login()
        sess_b = self._login()
        cfg = self._cfg()

        # 1. Auth/CSRF/Origin enforced on mutations
        st_noauth, _, _ = self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg}))
        self.assertEqual(st_noauth, 401)
        st_nocsrf, _, _ = self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg}), {k: v for k, v in sess_a.items() if k != "X-CSRF-Token"})
        self.assertEqual(st_nocsrf, 403)
        st_bad_orig, _, _ = self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg}), {**sess_a, "Origin": "https://evil.example"})
        self.assertEqual(st_bad_orig, 403)

        # 2. Path outside authorized root, traversal, and symlink rejected (400)
        cfg_out = json.loads(json.dumps(cfg))
        cfg_out["base"]["media_dir"] = "/etc/evil"
        self.assertEqual(self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg_out}), sess_a)[0], 400)
        cfg_trav = json.loads(json.dumps(cfg))
        cfg_trav["base"]["media_dir"] = str(self.auth_root / ".." / "escape")
        self.assertEqual(self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg_trav}), sess_a)[0], 400)
        sym_dir = self.auth_root / "sym_media"
        os.symlink("/tmp", sym_dir)
        cfg_sym = json.loads(json.dumps(cfg))
        cfg_sym["base"]["media_dir"] = str(sym_dir)
        self.assertEqual(self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg_sym}), sess_a)[0], 400)

        # 3. Incomplete recovery journal blocks prepare (409)
        rec_path = ic.recovery_path_for(self.state_out)
        rec_path.write_text(json.dumps({"install_in_progress": True, "phase": "env_written"}), encoding="utf-8")
        st_rec, _, data_rec = self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg}), sess_a)
        self.assertEqual(st_rec, 409)
        self.assertEqual(json.loads(data_rec)["error"], "recovery_incomplete")
        rec_path.unlink()

        # 4. Start refused before apply (409)
        self.assertEqual(self._req("POST", "/api/start/prepare", json.dumps({"config": cfg}), sess_a)[0], 409)

        # 5. Prepare nonce bound to session, action, plan_sha256, config_sha256 (wrong session, drift, replay rejected)
        st_p, hdr_p, data_p = self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg}), sess_a)
        self.assertEqual(st_p, 200)
        self.assertNotIn("access-control-allow-origin", hdr_p)
        prep = json.loads(data_p)
        nonce, plan_sha = prep["nonce"], prep["plan_sha256"]

        # Wrong session consumes & rejects (single-use)
        st_ws, _, _ = self._req("POST", "/api/apply", json.dumps({"config": cfg, "nonce": nonce, "plan_sha256": plan_sha, "confirm_apply": True}), sess_b)
        self.assertEqual(st_ws, 409)
        # Replay of consumed nonce rejected
        st_rep, _, _ = self._req("POST", "/api/apply", json.dumps({"config": cfg, "nonce": nonce, "plan_sha256": plan_sha, "confirm_apply": True}), sess_a)
        self.assertEqual(st_rep, 409)

        # Expired nonce rejected
        self.state._nonce_ttl_sec = 0.05
        prep_exp = json.loads(self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg}), sess_a)[2])
        time.sleep(0.08)
        st_exp, _, _ = self._req("POST", "/api/apply", json.dumps({"config": cfg, "nonce": prep_exp["nonce"], "plan_sha256": prep_exp["plan_sha256"], "confirm_apply": True}), sess_a)
        self.assertEqual(st_exp, 409)
        self.state._nonce_ttl_sec = 60.0

        # Config drift rejected
        prep_dr = json.loads(self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg}), sess_a)[2])
        cfg_dr = json.loads(json.dumps(cfg))
        cfg_dr["profiles"] = ["requests"]
        st_dr, _, _ = self._req("POST", "/api/apply", json.dumps({"config": cfg_dr, "nonce": prep_dr["nonce"], "plan_sha256": prep_dr["plan_sha256"], "confirm_apply": True}), sess_a)
        self.assertEqual(st_dr, 409)

        # Risky option requires CONFIRM
        cfg_risk = json.loads(json.dumps(cfg))
        cfg_risk["profiles"] = ["autoheal"]
        prep_rk = json.loads(self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg_risk}), sess_a)[2])
        self.assertTrue(prep_rk["requires_confirm_risky"])
        st_rk, _, _ = self._req("POST", "/api/apply", json.dumps({"config": cfg_risk, "nonce": prep_rk["nonce"], "plan_sha256": prep_rk["plan_sha256"], "confirm_apply": True, "confirm_risky_text": "NO"}), sess_a)
        self.assertEqual(st_rk, 409)

        # Existing .env requires allow_overwrite and preserves secret verbatim without echoing
        self.env_out.write_text(f"JELLYFIN_API_KEY={self.secret}\n", encoding="utf-8")
        os.chmod(self.env_out, 0o600)
        prep_ov = json.loads(self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg}), sess_a)[2])
        self.assertTrue(prep_ov["requires_overwrite"])
        self.assertEqual(prep_ov["preserved_secret_count"], 1)
        st_no_ov, _, _ = self._req("POST", "/api/apply", json.dumps({"config": cfg, "nonce": prep_ov["nonce"], "plan_sha256": prep_ov["plan_sha256"], "confirm_apply": True, "allow_overwrite": False}), sess_a)
        self.assertEqual(st_no_ov, 409)

        # Concurrent flock held -> 409 cleanly
        lpath = ic.lock_path_for(self.state_out)
        with lpath.open("w", encoding="utf-8") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            prep_lk = json.loads(self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg}), sess_a)[2])
            st_lk, _, _ = self._req("POST", "/api/apply", json.dumps({"config": cfg, "nonce": prep_lk["nonce"], "plan_sha256": prep_lk["plan_sha256"], "confirm_apply": True, "allow_overwrite": True}), sess_a)
            self.assertEqual(st_lk, 409)
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

        # 6. Happy-path Apply (0600, backup created, secret preserved & never echoed, zero host setup)
        prep_ok = json.loads(self._req("POST", "/api/apply/prepare", json.dumps({"config": cfg}), sess_a)[2])
        st_app, _, data_app = self._req(
            "POST", "/api/apply",
            json.dumps({"config": cfg, "nonce": prep_ok["nonce"], "plan_sha256": prep_ok["plan_sha256"], "confirm_apply": True, "allow_overwrite": True}),
            sess_a,
        )
        self.assertEqual(st_app, 200, data_app.decode("utf-8"))
        self.assertNotIn(self.secret, data_app.decode("utf-8"))
        self.assertEqual(stat.S_IMODE(self.env_out.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state_out.stat().st_mode), 0o600)
        self.assertIn(self.secret, self.env_out.read_text(encoding="utf-8"))
        # Host setup NOT run over Web Panel (dirs were not created automatically)
        self.assertFalse((self.auth_root / "data").exists())

        # 7. Start blocked when mount canaries missing (ready=false, empty nonce)
        st_sp1, _, data_sp1 = self._req("POST", "/api/start/prepare", json.dumps({"config": cfg}), sess_a)
        self.assertEqual(st_sp1, 200)
        sp1 = json.loads(data_sp1)
        self.assertFalse(sp1["ready"])
        self.assertEqual(sp1["nonce"], "")

        # 8. Canaries alone without nested data/media mountpoint must still block start
        (self.auth_root / "data").mkdir()
        (self.auth_root / "media").mkdir()
        (self.auth_root / "data" / ".mount_ok").write_text("ok\n", encoding="utf-8")
        (self.auth_root / "media" / ".mount_ok").write_text("ok\n", encoding="utf-8")
        st_sp_nm, _, data_sp_nm = self._req("POST", "/api/start/prepare", json.dumps({"config": cfg}), sess_a)
        self.assertEqual(st_sp_nm, 200)
        sp_nm = json.loads(data_sp_nm)
        self.assertFalse(sp_nm["ready"])
        self.assertTrue(any("mountpoint" in b.lower() for b in sp_nm["blockers"]), sp_nm)
        self.assertIn("blockers_i18n", sp_nm)
        self.assertEqual(sp_nm["blockers_i18n"]["en"], sp_nm["blockers"])
        self.assertTrue(any("Mountpoint-Verzeichnis" in b and "`" not in b for b in sp_nm["blockers_i18n"]["de"]), sp_nm["blockers_i18n"])
        self.assertNotIn(self.secret, json.dumps(sp_nm))
        self.assertIn("warnings_i18n", sp_nm)

        # Create nested mountpoint data/media -> Start prepare succeeds -> Start executes ONLY exact core compose up -d
        (self.auth_root / "data" / "media").mkdir()
        st_sp2, _, data_sp2 = self._req("POST", "/api/start/prepare", json.dumps({"config": cfg}), sess_a)
        self.assertEqual(st_sp2, 200)
        sp2 = json.loads(data_sp2)
        self.assertTrue(sp2["ready"], sp2)

        # Cannot reuse start nonce on /api/apply
        self.assertEqual(self._req("POST", "/api/apply", json.dumps({"config": cfg, "nonce": sp2["nonce"], "plan_sha256": sp2["plan_sha256"], "confirm_apply": True, "allow_overwrite": True}), sess_a)[0], 409)

        # Re-prepare and start cleanly
        sp3 = json.loads(self._req("POST", "/api/start/prepare", json.dumps({"config": cfg}), sess_a)[2])
        self.compose_calls.clear()
        st_st, _, data_st = self._req("POST", "/api/start", json.dumps({"config": cfg, "nonce": sp3["nonce"], "plan_sha256": sp3["plan_sha256"], "confirm_start": True}), sess_a)
        self.assertEqual(st_st, 200, data_st.decode("utf-8"))
        self.assertTrue(json.loads(data_st)["started"])
        self.assertNotIn(self.secret, data_st.decode("utf-8"))
        up_calls = [c for c in self.compose_calls if "up" in c]
        self.assertEqual(len(up_calls), 1)
        self.assertNotIn("--profile", up_calls[0])
        for forbidden in ("stop", "down", "prune", "--remove-orphans"):
            self.assertFalse(any(forbidden in c for c in self.compose_calls))

        # Frontend static sanity: all getElementById IDs exist and zero innerHTML
        idx_html = (REPO_ROOT / "scripts/web_panel_static/index.html").read_text(encoding="utf-8")
        app_js = (REPO_ROOT / "scripts/web_panel_static/app.js").read_text(encoding="utf-8")
        css_txt = (REPO_ROOT / "scripts/web_panel_static/styles.css").read_text(encoding="utf-8")
        missing = sorted(set(re.findall(r'getElementById\("([^"]+)"\)', app_js)) - set(re.findall(r'id="([^"]+)"', idx_html)))
        self.assertEqual(missing, [])
        self.assertNotIn("innerHTML", app_js)
        self.assertIn('rel="icon"', idx_html)
        self.assertIn("data:image/png;base64,", idx_html)
        self.assertIn('id="login-mode-pill"', idx_html)
        self.assertIn('id="bootstrap-warnings"', idx_html)
        self.assertIn("hash-text", css_txt)
        self.assertIn("min-width: 0", css_txt)
        self.assertIn("#bootstrap-table-wrap table { min-width: 580px; }", css_txt)
        self.assertIn("#plan-overrides-table table { min-width: 320px; }", css_txt)
        self.assertIn("overflow-wrap: anywhere", css_txt)
        self.assertIn("withBusyButton", app_js)
        self.assertIn("stripTicks", app_js)
        self.assertIn("stripTicks(loc.description)", app_js)
        self.assertIn("stripTicks(locCat.description)", app_js)
        self.assertIn("loginError", app_js)
        self.assertIn("pickI18n", app_js)
        self.assertIn("pickI18nList", app_js)
        self.assertIn("renderAll();\n      refreshPlan(true);", app_js)
        self.assertIn("free_on_root", app_js)
        self.assertIn("savedServerApplyEnabled", app_js)
        self.assertIn("apply_actions_lbl", app_js)
        self.assertTrue(any("[ACTIVE]" in r["en"] and "[AKTIV]" in r["de"] for r in web_panel.ROADMAP_ITEMS))


class WebPanelBootstrapIntegrationTests(unittest.TestCase):
    def _make_fake_service(
        self,
        *,
        kind: str,
        expected_key: str,
        state_store: dict,
        mode: str = "ok",
    ):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Handler(BaseHTTPRequestHandler):
            def _send(self, code: int, body: object, extra: dict[str, str] | None = None) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if extra:
                    for k, v in extra.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                state_store["gets"].append(self.path)
                if mode == "redirect":
                    self._send(302, {}, {"Location": "http://127.0.0.1:9/steal"})
                    return
                if mode == "unauthorized" or self.headers.get("X-Api-Key") != expected_key:
                    self._send(401, {"error": f"bad key {expected_key}"})
                    return
                if kind == "arr":
                    mapping = {
                        "/api/v3/rootfolder": state_store["roots"],
                        "/api/v3/tag": state_store["tags"],
                        "/api/v3/downloadclient": state_store["clients"],
                        "/api/v3/notification": state_store["notifs"],
                    }
                    self._send(200 if self.path in mapping else 404, mapping.get(self.path, {}))
                    return
                if kind == "prowlarr":
                    if self.path == "/api/v1/applications":
                        self._send(200, state_store["apps"])
                    elif self.path == "/api/v1/appprofile":
                        self._send(200, [{"id": 1, "name": "Standard"}])
                    elif self.path == "/api/v1/indexer":
                        self._send(200, state_store["indexers"])
                    else:
                        self._send(404, {})
                    return

            def do_POST(self) -> None:  # noqa: N802
                if self.headers.get("X-Api-Key") != expected_key:
                    self._send(401, {"error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                state_store["posts"].append((self.path, body))
                if kind == "arr":
                    if self.path == "/api/v3/rootfolder":
                        state_store["roots"].append(body)
                    elif self.path == "/api/v3/tag":
                        state_store["tags"].append({"id": len(state_store["tags"]) + 1, **body})
                    elif self.path == "/api/v3/downloadclient":
                        state_store["clients"].append(body)
                    elif self.path == "/api/v3/notification":
                        state_store["notifs"].append(body)
                elif kind == "prowlarr" and self.path == "/api/v1/applications":
                    state_store["apps"].append(body)
                self._send(201, body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, int(srv.server_address[1])

    def _start_panel(self, **kwargs):
        state = web_panel.PanelState(
            auth_token="bootstrap-panel-token-1234567890",
            repo_root=REPO_ROOT,
            static_dir=SCRIPTS / "web_panel_static",
            prereq_fn=_fake_prereqs,
            **kwargs,
        )
        srv = web_panel.create_server("127.0.0.1", 0, state)
        port = int(srv.server_address[1])
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return state, srv, port, t

    def _req(self, port: int, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        hdrs = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"}
        if headers:
            hdrs.update(headers)
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        if raw is not None:
            hdrs["Content-Length"] = str(len(raw))
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        rh = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, rh, data

    def _login(self, port: int, token: str = "bootstrap-panel-token-1234567890") -> dict[str, str]:
        st, hdrs, raw = self._req(port, "POST", "/api/auth/login", {"token": token})
        self.assertEqual(st, 200, raw)
        return {"Cookie": hdrs["set-cookie"].split(";", 1)[0], "X-CSRF-Token": json.loads(raw)["csrf_token"]}

    def _cfg(self, auth_root: Path, profiles: list[str]) -> dict:
        cfg = ic.default_config(ic.load_schema())
        cfg["base"].update({
            "timezone": "UTC",
            "config_dir": str(auth_root / "config"),
            "data_root": str(auth_root / "data"),
            "media_dir": str(auth_root / "media"),
            "transcode_dir": str(auth_root / "transcode"),
            "backup_dir": str(auth_root / "backups"),
            "mount_guard_require_separate_device": False,
        })
        cfg["profiles"] = profiles
        return cfg

    def _write_key_xml(self, cfg_dir: Path, subdir: str, key: str) -> None:
        d = cfg_dir / subdir
        d.mkdir(parents=True, exist_ok=True)
        p = d / "config.xml"
        p.write_text(f"<Config><ApiKey>{key}</ApiKey></Config>\n", encoding="utf-8")
        os.chmod(p, 0o600)

    def test_bootstrap_preview_readonly_and_authorized_apply_matrix(self) -> None:
        rad_key = "radarrSecretKey_1234567890"
        son_key = "sonarrSecretKey_1234567890"
        pro_key = "prowlarrSecretKey_1234567890"
        jf_key = "jellyfinSecretKey_1234567890"
        all_secrets = [rad_key, son_key, pro_key, jf_key]

        # Existing custom Radarr download client must remain completely untouched
        custom_sab = {"name": "CustomUserSAB", "implementation": "Sabnzbd", "fields": [{"name": "host", "value": "custom-host"}]}
        rad_state = {"roots": [], "tags": [], "clients": [custom_sab], "notifs": [], "gets": [], "posts": []}
        son_state = {"roots": [], "tags": [], "clients": [], "notifs": [], "gets": [], "posts": []}
        pro_state = {"apps": [], "indexers": [], "gets": [], "posts": []}

        rad_srv, rad_port = self._make_fake_service(kind="arr", expected_key=rad_key, state_store=rad_state)
        son_srv, son_port = self._make_fake_service(kind="arr", expected_key=son_key, state_store=son_state, mode="unauthorized")
        pro_srv, pro_port = self._make_fake_service(kind="prowlarr", expected_key=pro_key, state_store=pro_state)
        redir_srv, redir_port = self._make_fake_service(kind="arr", expected_key=rad_key, state_store={"roots": [], "tags": [], "clients": [], "notifs": [], "gets": [], "posts": []}, mode="redirect")

        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                auth_root = root / "runtime"
                cfg_dir = auth_root / "config"
                cfg_dir.mkdir(parents=True)
                self._write_key_xml(cfg_dir, "radarr", rad_key)
                self._write_key_xml(cfg_dir, "sonarr", son_key)
                self._write_key_xml(cfg_dir, "prowlarr", pro_key)
                sab_dir = cfg_dir / "sabnzbd"
                sab_dir.mkdir()
                sab_ini = sab_dir / "sabnzbd.ini"
                sab_ini.write_text("api_key = sabSecretKey_1234567890\n", encoding="utf-8")
                os.chmod(sab_ini, 0o600)
                all_secrets.append("sabSecretKey_1234567890")

                env_file = root / ".env"
                state_file = auth_root / "installer-state.json"
                base_env = "\n".join([
                    f"CONFIG_DIR={cfg_dir}",
                    f"RADARR_PORT={rad_port}",
                    f"SONARR_PORT={son_port}",
                    f"PROWLARR_PORT={pro_port}",
                    f"JELLYFIN_API_KEY={jf_key}",
                    # Poisoned external URL must be ignored (force_internal_urls=True, use_loopback=True)
                    "RADARR_URL=https://evil.example.com",
                    "SABNZBD_URL=https://evil.example.com",
                ]) + "\n"
                env_file.write_text(base_env, encoding="utf-8")
                os.chmod(env_file, 0o600)
                orig_env_bytes = env_file.read_bytes()

                # 1. Read-only panel: preview works with 0 mutations; apply returns 404
                _rs, r_srv, r_port, r_t = self._start_panel(
                    env_status_path=env_file,
                    state_output_path=state_file,
                    authorized_data_root=auth_root,
                    enable_apply=False,
                )
                try:
                    rsess = self._login(r_port)
                    cfg_mm = self._cfg(auth_root, ["media-management"])
                    st_ro, rh_ro, raw_ro = self._req(r_port, "POST", "/api/bootstrap/preview", {"config": cfg_mm, "discover_keys": True}, rsess)
                    self.assertEqual(st_ro, 200, raw_ro)
                    self.assertNotIn("access-control-allow-origin", rh_ro)
                    ro_data = json.loads(raw_ro)
                    self.assertFalse(ro_data["apply_enabled"])
                    self.assertEqual(ro_data["nonce"], "")
                    self.assertEqual(rad_state["posts"], [])
                    self.assertEqual(pro_state["gets"], [])  # unselected profile usenet => 0 calls to Prowlarr!
                    self.assertEqual(env_file.read_bytes(), orig_env_bytes)
                    for sec in all_secrets:
                        self.assertNotIn(sec, raw_ro.decode("utf-8"))

                    st_404, _, _ = self._req(r_port, "POST", "/api/bootstrap/apply", {"config": cfg_mm, "confirm_bootstrap": True}, rsess)
                    self.assertEqual(st_404, 404)
                finally:
                    r_srv.shutdown()
                    r_srv.server_close()
                    r_t.join(timeout=5)

                # 2. Authorized panel (--enable-apply)
                pstate, p_srv, p_port, p_t = self._start_panel(
                    env_status_path=env_file,
                    state_output_path=state_file,
                    authorized_data_root=auth_root,
                    enable_apply=True,
                    nonce_ttl_sec=0.25,
                )
                try:
                    sess_a = self._login(p_port)
                    sess_b = self._login(p_port)
                    cfg_both = self._cfg(auth_root, ["media-management", "usenet", "requests"])

                    # Auth / CSRF / Host / Origin / disallowed browser fields
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both})[0], 401)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both}, {"Cookie": sess_a["Cookie"], "X-CSRF-Token": "bad"})[0], 403)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both}, {**sess_a, "Origin": "http://evil.example"})[0], 403)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both}, {**sess_a, "Host": "evil.example"})[0], 403)
                    for bad_field in ("url", "config_dir", "env_file", "command", "save_discovered_env", "api_key"):
                        st_bf, _, _ = self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, bad_field: "x"}, sess_a)
                        self.assertEqual(st_bf, 400, bad_field)

                    # Incomplete recovery journal blocks preview & apply
                    rec_path = ic.recovery_path_for(state_file)
                    rec_path.write_text(json.dumps({"install_in_progress": True, "phase": "env_written"}), encoding="utf-8")
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both}, sess_a)[0], 409)
                    rec_path.unlink()

                    # State profile mismatch fails closed
                    state_file.write_text(json.dumps(self._cfg(auth_root, ["media-management"])), encoding="utf-8")
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both}, sess_a)[0], 409)
                    state_file.write_text(json.dumps(cfg_both), encoding="utf-8")

                    # Out-of-root / symlink CONFIG_DIR refused on discover_keys=True
                    outside = root / "outside_cfg"
                    outside.mkdir()
                    env_file.write_text(base_env.replace(f"CONFIG_DIR={cfg_dir}", f"CONFIG_DIR={outside}"), encoding="utf-8")
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "discover_keys": True}, sess_a)[0], 400)
                    env_file.write_text(base_env, encoding="utf-8")
                    sym_cfg = auth_root / "config_sym"
                    sym_cfg.symlink_to(cfg_dir)
                    env_file.write_text(base_env.replace(f"CONFIG_DIR={cfg_dir}", f"CONFIG_DIR={sym_cfg}"), encoding="utf-8")
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "discover_keys": True}, sess_a)[0], 400)
                    sym_cfg.unlink()
                    env_file.write_text(base_env, encoding="utf-8")

                    # Missing keys (discover_keys=False) => honest missing_key statuses, 0 API calls
                    rad_state["gets"].clear()
                    st_mk, _, raw_mk = self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "discover_keys": False, "lang": "de"}, sess_a)
                    self.assertEqual(st_mk, 200, raw_mk)
                    mk = json.loads(raw_mk)
                    self.assertGreaterEqual(mk["summary"]["missing_key"], 3)
                    self.assertEqual(rad_state["gets"], [])
                    self.assertIn("Seerr erfordert zuerst", raw_mk.decode("utf-8"))
                    self.assertIn("Bazarr bleibt standardmäßig manuell", raw_mk.decode("utf-8"))
                    self.assertIn("SERVICE_SETUP.de.md", raw_mk.decode("utf-8"))

                    # Redirect endpoint rejected with redirect_blocked hint & zero key leak
                    env_file.write_text(base_env.replace(f"RADARR_PORT={rad_port}", f"RADARR_PORT={redir_port}"), encoding="utf-8")
                    st_rd, _, raw_rd = self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "discover_keys": True}, sess_a)
                    self.assertEqual(st_rd, 200, raw_rd)
                    rd = json.loads(raw_rd)
                    self.assertTrue(any(e["hint_code"] == "redirect_blocked" for e in rd["errors"]), rd["errors"])
                    for sec in all_secrets:
                        self.assertNotIn(sec, raw_rd.decode("utf-8"))
                    env_file.write_text(base_env, encoding="utf-8")
                    orig_env_bytes = env_file.read_bytes()

                    # Preview with discover_keys=True: Radarr planned, Sonarr 401 partial failure, Prowlarr planned (0 indexers!)
                    pstate._nonce_ttl_sec = 0.25
                    st_exp, _, raw_exp = self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "discover_keys": True}, sess_a)
                    self.assertEqual(st_exp, 200, raw_exp)
                    exp_data = json.loads(raw_exp)
                    time.sleep(0.32)
                    self.assertEqual(
                        self._req(p_port, "POST", "/api/bootstrap/apply", {"config": cfg_both, "discover_keys": True, "nonce": exp_data["nonce"], "plan_sha256": exp_data["plan_sha256"], "confirm_bootstrap": True}, sess_a)[0],
                        409,
                    )

                    pstate._nonce_ttl_sec = 180.0
                    prev1 = json.loads(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "discover_keys": True}, sess_a)[2])
                    self.assertFalse(prev1["ok"])  # Sonarr 401 honest partial failure!
                    self.assertTrue(any(e["hint_code"] == "auth_failed" for e in prev1["errors"]), prev1["errors"])
                    self.assertTrue(
                        all(
                            "en" in e.get("message_i18n", {}) and "de" in e.get("message_i18n", {})
                            and "en" in e.get("hint_i18n", {}) and "de" in e.get("hint_i18n", {})
                            for e in prev1["errors"]
                        ),
                        prev1["errors"],
                    )
                    self.assertTrue(any("Authentifizierung" in e["hint_i18n"]["de"] or "API-Key" in e["hint_i18n"]["de"] for e in prev1["errors"]), prev1["errors"])
                    self.assertTrue(
                        all(
                            "en" in a.get("detail_i18n", {}) and "de" in a.get("detail_i18n", {})
                            and "en" in a.get("hint_i18n", {}) and "de" in a.get("hint_i18n", {})
                            for a in prev1["actions"]
                        ),
                        prev1["actions"],
                    )
                    self.assertIn("warnings_i18n", prev1)
                    self.assertIn("next_steps_i18n", prev1)
                    self.assertEqual(prev1["warnings_i18n"]["en"], prev1["warnings"])
                    self.assertEqual(prev1["next_steps_i18n"]["en"], prev1["next_steps"])
                    self.assertEqual(prev1["indexers_configured"], 0)
                    self.assertFalse(prev1["env_modified"])
                    self.assertEqual(prev1["saved_env_key_names"], [])
                    for sec in all_secrets:
                        self.assertNotIn(sec, json.dumps(prev1))

                    # Nonce guards: missing confirm, wrong session, cross-action, concurrent flock, drift, replay
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/apply", {"config": cfg_both, "discover_keys": True, "nonce": prev1["nonce"], "plan_sha256": prev1["plan_sha256"]}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/apply", {"config": cfg_both, "discover_keys": True, "nonce": prev1["nonce"], "plan_sha256": prev1["plan_sha256"], "confirm_bootstrap": True}, sess_b)[0], 409)

                    # Re-issue after wrong-session consumed nonce
                    prev1 = json.loads(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "discover_keys": True}, sess_a)[2])
                    cross_n = pstate.issue_nonce(session_key=f"cookie:{sess_a['Cookie'].split('=', 1)[1]}", action="apply", plan_sha256=prev1["plan_sha256"], config_sha256="x")
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/apply", {"config": cfg_both, "discover_keys": True, "nonce": cross_n, "plan_sha256": prev1["plan_sha256"], "confirm_bootstrap": True}, sess_a)[0], 409)

                    # Concurrent flock blocks apply cleanly
                    lock_f = ic.lock_path_for(state_file)
                    with lock_f.open("a+") as lf:
                        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        st_lk, _, _ = self._req(p_port, "POST", "/api/bootstrap/apply", {"config": cfg_both, "discover_keys": True, "nonce": prev1["nonce"], "plan_sha256": prev1["plan_sha256"], "confirm_bootstrap": True}, sess_a)
                        self.assertEqual(st_lk, 409)
                        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

                    # Service state drift between preview & apply fails closed!
                    rad_state["tags"].append({"id": 1, "label": "keep"})
                    st_dr, _, raw_dr = self._req(p_port, "POST", "/api/bootstrap/apply", {"config": cfg_both, "discover_keys": True, "nonce": prev1["nonce"], "plan_sha256": prev1["plan_sha256"], "confirm_bootstrap": True}, sess_a)
                    self.assertEqual(st_dr, 409, raw_dr)
                    self.assertIn("plan_drift", raw_dr.decode("utf-8"))

                    # Fresh preview + confirmed apply (partial failure isolated; Radarr & Prowlarr succeed, custom SAB untouched!)
                    prev2 = json.loads(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "discover_keys": True}, sess_a)[2])
                    rad_state["posts"].clear()
                    pro_state["posts"].clear()
                    st_ap1, _, raw_ap1 = self._req(p_port, "POST", "/api/bootstrap/apply", {"config": cfg_both, "discover_keys": True, "nonce": prev2["nonce"], "plan_sha256": prev2["plan_sha256"], "confirm_bootstrap": True}, sess_a)
                    self.assertEqual(st_ap1, 200, raw_ap1)
                    ap1 = json.loads(raw_ap1)
                    self.assertTrue(ap1["applied"])
                    self.assertTrue(ap1["partial_failure"])  # Sonarr 401 still honestly reported!
                    self.assertFalse(ap1["ok"])
                    self.assertFalse(ap1["env_modified"])
                    self.assertEqual(env_file.read_bytes(), orig_env_bytes)
                    self.assertIn(custom_sab, rad_state["clients"])
                    self.assertEqual(len(rad_state["clients"]), 1)  # no duplicate SAB!
                    self.assertEqual(pro_state["indexers"], [])
                    for sec in all_secrets:
                        self.assertNotIn(sec, raw_ap1.decode("utf-8"))

                    # Replay of same nonce rejected
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/apply", {"config": cfg_both, "discover_keys": True, "nonce": prev2["nonce"], "plan_sha256": prev2["plan_sha256"], "confirm_bootstrap": True}, sess_a)[0], 409)

                    # Idempotent re-preview & re-apply => 0 additional POSTs!
                    rad_posts_before = len(rad_state["posts"])
                    pro_posts_before = len(pro_state["posts"])
                    prev3 = json.loads(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "discover_keys": True}, sess_a)[2])
                    self.assertEqual(prev3["summary"]["planned"], 0)
                    st_ap2, _, raw_ap2 = self._req(p_port, "POST", "/api/bootstrap/apply", {"config": cfg_both, "discover_keys": True, "nonce": prev3["nonce"], "plan_sha256": prev3["plan_sha256"], "confirm_bootstrap": True}, sess_a)
                    self.assertEqual(st_ap2, 200, raw_ap2)
                    self.assertEqual(len(rad_state["posts"]), rad_posts_before)
                    self.assertEqual(len(pro_state["posts"]), pro_posts_before)
                    self.assertEqual(env_file.read_bytes(), orig_env_bytes)

                    # Duplicate host ports in .env fail closed (HTTP 400 DE/EN, zero nonce, zero upstream POSTs)
                    env_file.write_text(
                        env_file.read_text(encoding="utf-8") + "\nRADARR_PORT=18989\nSONARR_PORT=18989\n",
                        encoding="utf-8",
                    )
                    rad_posts_c = len(rad_state["posts"])
                    pro_posts_c = len(pro_state["posts"])
                    st_dup, _, raw_dup = self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "lang": "de"}, sess_a)
                    self.assertEqual(st_dup, 400, raw_dup)
                    dup_obj = json.loads(raw_dup)
                    self.assertIn("Host port conflict", dup_obj["error_i18n"]["en"])
                    self.assertIn("Host-Port-Konflikt", dup_obj["error_i18n"]["de"])
                    self.assertNotIn("nonce", dup_obj)
                    self.assertEqual(len(rad_state["posts"]), rad_posts_c)
                    self.assertEqual(len(pro_state["posts"]), pro_posts_c)

                    # Restore unique ports and verify unexpected XML root tag marker never leaks into Web response
                    env_file.write_bytes(orig_env_bytes)
                    marker_xml = "WEB_ROOT_TAG_MARKER_777"
                    (cfg_dir / "radarr" / "config.xml").write_text(f"<{marker_xml}><ApiKey>SYNTH_INNER_888</ApiKey></{marker_xml}>", encoding="utf-8")
                    st_mk, _, raw_mk = self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "discover_keys": True, "lang": "de"}, sess_a)
                    self.assertEqual(st_mk, 200, raw_mk)
                    mk_txt = raw_mk.decode("utf-8")
                    self.assertNotIn(marker_xml, mk_txt)
                    self.assertNotIn("SYNTH_INNER_888", mk_txt)

                    # Preset validation: invalid preset_profile / preset_lang / non-string / disallowed preset_backup_file -> 400
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "preset_profile": "aggressive"}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "preset_profile": "conservative", "preset_lang": "fr"}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "preset_profile": 123}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "preset_backup_file": "/tmp/x.json"}, sess_a)[0], 400)

                    # Nonce issued for preset_profile="none" MUST be rejected when apply sends preset_profile="conservative"
                    prev_none = json.loads(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "preset_profile": "none"}, sess_a)[2])
                    st_pdrift, _, raw_pdrift = self._req(
                        p_port,
                        "POST",
                        "/api/bootstrap/apply",
                        {
                            "config": cfg_both,
                            "preset_profile": "conservative",
                            "preset_lang": "de",
                            "nonce": prev_none["nonce"],
                            "plan_sha256": prev_none["plan_sha256"],
                            "confirm_bootstrap": True,
                        },
                        sess_a,
                    )
                    self.assertEqual(st_pdrift, 409, raw_pdrift)
                    self.assertFalse((state_file.parent / "bootstrap-presets-backup.json").exists())

                    # Preview with conservative preset writes zero backup files
                    st_pp, _, raw_pp = self._req(
                        p_port,
                        "POST",
                        "/api/bootstrap/preview",
                        {"config": cfg_both, "preset_profile": "conservative", "preset_lang": "de", "lang": "de"},
                        sess_a,
                    )
                    self.assertEqual(st_pp, 200, raw_pp)
                    pp_obj = json.loads(raw_pp)
                    self.assertEqual(pp_obj["preset_profile"], "conservative")
                    self.assertEqual(pp_obj["preset_lang"], "de")
                    self.assertFalse(pp_obj["preset_backup_saved"])
                    self.assertFalse((state_file.parent / "bootstrap-presets-backup.json").exists())

                    # Block B/C/WP-4 extra preset validation (reject bool-as-int, out-of-range delay/CF bypass, non-bool flags -> 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "delay_minutes": True}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "delay_minutes": 10}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "delay_minutes": 1500}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "delay_minutes": 0, "delay_bypass_cf_score": 10000}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "delay_minutes": 180, "delay_bypass_cf_score": 100001}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "delay_minutes": 180, "delay_bypass_cf_score": True}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "enable_jellyfin_realtime_monitor": "true"}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "arr_remove_completed": 1}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "arr_remove_failed": "yes"}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "prowlarr_anime_categories": "true"}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "sab_low_impact": "yes"}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "sab_safety": 1}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "sab_allow_internal_host": 1}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "bazarr_link": "true"}, sess_a)[0], 400)
                    self.assertEqual(self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "bazarr_defaults": "true"}, sess_a)[0], 400)

                    # WP-4 preview defaults stay OFF / 0; explicit opt-ins echo cleanly with 0 secrets
                    prev_wp4_off = json.loads(
                        self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "preset_profile": "none"}, sess_a)[2]
                    )
                    for k_bool in (
                        "enable_jellyfin_realtime_monitor",
                        "arr_remove_completed",
                        "arr_remove_failed",
                        "prowlarr_anime_categories",
                        "sab_safety",
                        "bazarr_defaults",
                    ):
                        self.assertIs(prev_wp4_off[k_bool], False, k_bool)
                    self.assertEqual(prev_wp4_off["delay_bypass_cf_score"], 0)

                    st_wp4_on, _, raw_wp4_on = self._req(
                        p_port,
                        "POST",
                        "/api/bootstrap/preview",
                        {
                            "config": cfg_both,
                            "preset_profile": "conservative",
                            "preset_lang": "de",
                            "enable_jellyfin_realtime_monitor": True,
                            "delay_minutes": 180,
                            "delay_bypass_cf_score": 10000,
                            "arr_remove_completed": True,
                            "arr_remove_failed": True,
                            "prowlarr_anime_categories": True,
                            "sab_safety": True,
                            "bazarr_defaults": True,
                            "lang": "de",
                        },
                        sess_a,
                    )
                    self.assertEqual(st_wp4_on, 200, raw_wp4_on)
                    wp4_on = json.loads(raw_wp4_on)
                    self.assertIs(wp4_on["enable_jellyfin_realtime_monitor"], True)
                    self.assertEqual(wp4_on["delay_bypass_cf_score"], 10000)
                    self.assertIs(wp4_on["arr_remove_completed"], True)
                    self.assertIs(wp4_on["arr_remove_failed"], True)
                    self.assertIs(wp4_on["prowlarr_anime_categories"], True)
                    self.assertIs(wp4_on["sab_safety"], True)
                    self.assertIs(wp4_on["bazarr_defaults"], True)
                    self.assertFalse(wp4_on["preset_backup_saved"])
                    for sec in all_secrets:
                        self.assertNotIn(sec, raw_wp4_on.decode("utf-8"))

                    # Nonce issued for defaults MUST be rejected when apply flips any Block B/C/WP-4 flag (409 drift)
                    for drifted in (
                        {"delay_minutes": 180},
                        {"delay_minutes": 180, "delay_bypass_cf_score": 10000},
                        {"enable_jellyfin_realtime_monitor": True},
                        {"arr_remove_completed": True},
                        {"arr_remove_failed": True},
                        {"prowlarr_anime_categories": True},
                        {"sab_safety": True},
                        {"sab_allow_internal_host": True},
                        {"bazarr_link": True},
                        {"bazarr_defaults": True},
                    ):
                        prev_no_delay = json.loads(
                            self._req(p_port, "POST", "/api/bootstrap/preview", {"config": cfg_both, "preset_profile": "none", "delay_minutes": 0}, sess_a)[2]
                        )
                        st_ddrift, _, raw_ddrift = self._req(
                            p_port,
                            "POST",
                            "/api/bootstrap/apply",
                            {
                                "config": cfg_both,
                                "preset_profile": "none",
                                "delay_minutes": 0,
                                **drifted,
                                "nonce": prev_no_delay["nonce"],
                                "plan_sha256": prev_no_delay["plan_sha256"],
                                "confirm_bootstrap": True,
                            },
                            sess_a,
                        )
                        self.assertEqual(st_ddrift, 409, (drifted, raw_ddrift))
                finally:
                    p_srv.shutdown()
                    p_srv.server_close()
                    p_t.join(timeout=5)
        finally:
            for s in (rad_srv, son_srv, pro_srv, redir_srv):
                s.shutdown()
                s.server_close()

    def test_cli_authorized_data_root_config_dir_precedence_and_block_c_flags(self) -> None:
        """Real CLI web_panel.py --authorized-data-root flow without manual PanelState workarounds."""
        import shutil
        import socket
        import subprocess
        import urllib.error
        import urllib.request

        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        with tempfile.TemporaryDirectory(prefix="bp85-cli-") as td:
            root = Path(td)
            iso = root / "iso"
            iso.mkdir()
            shutil.copy2(REPO_ROOT / "docker-compose.yml", iso / "docker-compose.yml")
            shutil.copy2(REPO_ROOT / ".env.example", iso / ".env.example")
            shutil.copytree(REPO_ROOT / "compose", iso / "compose")
            shutil.copytree(REPO_ROOT / "scripts", iso / "scripts")
            # Seed decoy inside repo/runtime/config that MUST NEVER be used under custom --authorized-data-root
            decoy_dir = iso / "runtime" / "config" / "radarr"
            decoy_dir.mkdir(parents=True)
            decoy_tok = "decoyRadTok_999999999999"
            (decoy_dir / "config.xml").write_text(f"<Config><ApiKey>{decoy_tok}</ApiKey></Config>\n", encoding="utf-8")

            custom = root / "custom-auth"
            rad_dir = custom / "config" / "radarr"
            other_dir = custom / "other-config" / "radarr"
            rad_dir.mkdir(parents=True)
            other_dir.mkdir(parents=True)
            (custom / "data" / "media").mkdir(parents=True)
            (custom / "media").mkdir(parents=True)
            (custom / "transcode").mkdir(parents=True)
            (custom / "backups").mkdir(parents=True)
            real_tok = "customRadTok_0123456789abcdef"
            other_tok = "otherRadTok_fedcba9876543210"
            (rad_dir / "config.xml").write_text(f"<Config><ApiKey>{real_tok}</ApiKey></Config>\n", encoding="utf-8")
            (other_dir / "config.xml").write_text(f"<Config><ApiKey>{other_tok}</ApiKey></Config>\n", encoding="utf-8")

            port = _free_port()
            panel_tok = "bp85-panel-tok-0123456789abcdef"
            env = {**os.environ, "PANEL_AUTH_TOKEN": panel_tok, "PYTHONDONTWRITEBYTECODE": "1"}
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(iso / "scripts" / "web_panel.py"),
                    "--host", "127.0.0.1",
                    "--port", str(port),
                    "--enable-apply",
                    "--authorized-data-root", str(custom),
                ],
                cwd=str(iso),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            base = f"http://127.0.0.1:{port}"
            try:
                for _ in range(50):
                    try:
                        with urllib.request.urlopen(f"{base}/", timeout=2) as r:
                            if r.status == 200:
                                break
                    except Exception:
                        time.sleep(0.1)
                else:
                    self.fail("web_panel.py CLI failed to start")

                import http.cookiejar
                cj = http.cookiejar.CookieJar()
                op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

                def _call(method: str, path: str, body: dict | None = None, csrf: str = "") -> tuple[int, dict]:
                    hdrs = {"Origin": base}
                    data = None
                    if body is not None:
                        hdrs["Content-Type"] = "application/json"
                        data = json.dumps(body).encode("utf-8")
                    if csrf:
                        hdrs["X-CSRF-Token"] = csrf
                    r = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
                    try:
                        with op.open(r, timeout=8) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as exc:
                        raw = exc.read().decode("utf-8")
                        exc.close()
                        return exc.code, json.loads(raw)

                st_l, lg = _call("POST", "/api/auth/login", {"token": panel_tok})
                self.assertEqual(st_l, 200, lg)
                csrf = lg["csrf_token"]

                cfg = ic.default_config(ic.load_schema())
                cfg["base"]["data_root"] = str(custom / "data")
                cfg["base"]["config_dir"] = str(custom / "config")
                cfg["base"]["media_dir"] = str(custom / "media")
                cfg["base"]["transcode_dir"] = str(custom / "transcode")
                cfg["base"]["backup_dir"] = str(custom / "backups")
                cfg["profiles"] = ["media-management", "usenet"]

                # 1. No .env & no state yet: uses clean_cfg["base"]["config_dir"] inside custom root
                #    and echoes sab_allow_internal_host / bazarr_link as explicit bools (no secrets)
                st_1, b1 = _call(
                    "POST",
                    "/api/bootstrap/preview",
                    {"config": cfg, "discover_keys": True, "sab_allow_internal_host": True, "bazarr_link": True},
                    csrf,
                )
                self.assertEqual(st_1, 200, b1)
                self.assertEqual(b1["discovered_key_names"], ["RADARR_API_KEY"])
                self.assertIs(b1["sab_allow_internal_host"], True)
                self.assertIs(b1["bazarr_link"], True)
                for sec in (real_tok, other_tok, decoy_tok, panel_tok):
                    self.assertNotIn(sec, json.dumps(b1))

                # Default off bools explicitly False
                st_off, boff = _call("POST", "/api/bootstrap/preview", {"config": cfg, "discover_keys": False}, csrf)
                self.assertEqual(st_off, 200, boff)
                self.assertIs(boff["sab_allow_internal_host"], False)
                self.assertIs(boff["bazarr_link"], False)

                # 2. Unset config_dir everywhere falls back strictly to <authorized_root>/config (never repo/runtime/config)
                cfg_unset = json.loads(json.dumps(cfg))
                cfg_unset["base"]["config_dir"] = ""
                st_u, bu = _call("POST", "/api/bootstrap/preview", {"config": cfg_unset, "discover_keys": True}, csrf)
                self.assertEqual(st_u, 200, bu)
                self.assertEqual(bu["discovered_key_names"], ["RADARR_API_KEY"])
                self.assertNotIn(decoy_tok, json.dumps(bu))

                # 3. Default schema ./runtime/config outside custom root stays fail-closed (400)
                cfg_rel = json.loads(json.dumps(cfg))
                cfg_rel["base"]["config_dir"] = "./runtime/config"
                st_rel, brel = _call("POST", "/api/bootstrap/preview", {"config": cfg_rel, "discover_keys": True}, csrf)
                self.assertEqual(st_rel, 400, brel)

                # 4. Step 1 Apply writes .env (CONFIG_DIR=<custom>/config) and installer-state.json
                st_pr, bpr = _call("POST", "/api/apply/prepare", {"config": cfg}, csrf)
                self.assertEqual(st_pr, 200, bpr)
                st_ap, bap = _call(
                    "POST",
                    "/api/apply",
                    {"config": cfg, "nonce": bpr["nonce"], "plan_sha256": bpr["plan_sha256"], "confirm_apply": True},
                    csrf,
                )
                self.assertEqual(st_ap, 200, bap)
                self.assertTrue(bap["applied"])
                env_path = iso / ".env"
                self.assertTrue(env_path.is_file())
                self.assertIn(f"CONFIG_DIR={custom / 'config'}", env_path.read_text(encoding="utf-8"))

                # 5. Applied state wins over mismatched request config_dir when .env omits CONFIG_DIR
                stripped = "\n".join(
                    ln for ln in env_path.read_text(encoding="utf-8").splitlines() if not ln.startswith("CONFIG_DIR=")
                ) + "\n"
                env_path.write_text(stripped, encoding="utf-8")
                cfg_other = json.loads(json.dumps(cfg))
                cfg_other["base"]["config_dir"] = str(custom / "other-config")
                st_st, bst = _call("POST", "/api/bootstrap/preview", {"config": cfg_other, "discover_keys": True}, csrf)
                self.assertEqual(st_st, 200, bst)
                self.assertEqual(bst["discovered_key_names"], ["RADARR_API_KEY"])
                # Prove discovery used applied <custom>/config rather than request <custom>/other-config:
                # remove real radarr key while other-config still holds otherRadTok
                (rad_dir / "config.xml").unlink()
                st_st2, bst2 = _call("POST", "/api/bootstrap/preview", {"config": cfg_other, "discover_keys": True}, csrf)
                self.assertEqual(st_st2, 200, bst2)
                self.assertEqual(bst2["discovered_key_names"], [])

                # 6. Legacy .env with CONFIG_DIR outside custom root stays fail-closed (400 invalid_config_dir)
                (rad_dir / "config.xml").write_text(f"<Config><ApiKey>{real_tok}</ApiKey></Config>\n", encoding="utf-8")
                env_path.write_text(stripped + f"CONFIG_DIR={iso / 'runtime' / 'config'}\n", encoding="utf-8")
                st_leg, bleg = _call("POST", "/api/bootstrap/preview", {"config": cfg, "discover_keys": True}, csrf)
                self.assertEqual(st_leg, 400, bleg)
                self.assertEqual(bleg["error"], "invalid_config_dir")

                # 7. Resolved config_dir drift between preview and apply fails closed (409)
                env_path.write_text(stripped + f"CONFIG_DIR={custom / 'config'}\n", encoding="utf-8")
                st_d1, bd1 = _call("POST", "/api/bootstrap/preview", {"config": cfg, "discover_keys": True}, csrf)
                self.assertEqual(st_d1, 200, bd1)
                self.assertTrue(bd1["nonce"])
                env_path.write_text(stripped + f"CONFIG_DIR={custom / 'other-config'}\n", encoding="utf-8")
                st_d2, bd2 = _call(
                    "POST",
                    "/api/bootstrap/apply",
                    {
                        "config": cfg,
                        "discover_keys": True,
                        "nonce": bd1["nonce"],
                        "plan_sha256": bd1["plan_sha256"],
                        "confirm_bootstrap": True,
                    },
                    csrf,
                )
                self.assertEqual(st_d2, 409, bd2)

                # 8. Symlinked CONFIG_DIR inside custom root stays fail-closed (400 invalid_config_dir)
                sym_dir = custom / "sym-config"
                os.symlink(iso / "runtime" / "config", sym_dir)
                env_path.write_text(stripped + f"CONFIG_DIR={sym_dir}\n", encoding="utf-8")
                st_sy, bsy = _call("POST", "/api/bootstrap/preview", {"config": cfg, "discover_keys": True}, csrf)
                self.assertEqual(st_sy, 400, bsy)
                self.assertEqual(bsy["error"], "invalid_config_dir")
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                for fh in (proc.stdout, proc.stderr):
                    if fh is not None:
                        fh.close()


if __name__ == "__main__":
    unittest.main()
