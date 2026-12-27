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
        missing = sorted(set(re.findall(r'getElementById\("([^"]+)"\)', app_js)) - set(re.findall(r'id="([^"]+)"', idx_html)))
        self.assertEqual(missing, [])
        self.assertNotIn("innerHTML", app_js)


if __name__ == "__main__":
    unittest.main()
