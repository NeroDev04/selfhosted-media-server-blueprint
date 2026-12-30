"""Isolated tests for scripts/bootstrap_stack.py using a synthetic local HTTP server."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import bootstrap_stack  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402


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


    def test_safe_key_discovery_guards_and_manual_env_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "config"
            rad_dir = cfg_dir / "radarr"
            pro_dir = cfg_dir / "prowlarr"
            sab_dir = cfg_dir / "sabnzbd"
            son_dir = cfg_dir / "sonarr"
            for d in (rad_dir, pro_dir, sab_dir, son_dir):
                d.mkdir(parents=True)

            rad_key = "11112222333344445555666677778888"
            pro_key = "aaaa1111bbbb2222cccc3333dddd4444"
            sab_key = "99998888777766665555444433332222"
            (rad_dir / "config.xml").write_text(f"<Config><ApiKey>{rad_key}</ApiKey></Config>\n", encoding="utf-8")
            (pro_dir / "config.xml").write_text(f"<Config><ApiKey>{pro_key}</ApiKey></Config>\n", encoding="utf-8")
            (sab_dir / "sabnzbd.ini").write_text(f"[misc]\napi_key = {sab_key}\n", encoding="utf-8")

            # XML DTD/ENTITY rejected
            (son_dir / "config.xml").write_text(
                '<!DOCTYPE x [<!ENTITY a "evil">]><Config><ApiKey>deadbeef12345678</ApiKey></Config>',
                encoding="utf-8",
            )
            disc, names, warns = bootstrap_stack.discover_local_api_keys(
                cfg_dir,
                services={"radarr", "sonarr", "prowlarr", "sabnzbd"},
                authorized_root=root,
            )
            self.assertEqual(disc["RADARR_API_KEY"], rad_key)
            self.assertEqual(disc["PROWLARR_API_KEY"], pro_key)
            self.assertEqual(disc["SABNZBD_API_KEY"], sab_key)
            self.assertNotIn("SONARR_API_KEY", disc)
            self.assertTrue(any("DTD" in w for w in warns), warns)
            self.assertNotIn(rad_key, json.dumps(names + warns))

            # World-writable file refused
            os.chmod(sab_dir / "sabnzbd.ini", 0o666)
            disc_ww, _, warns_ww = bootstrap_stack.discover_local_api_keys(cfg_dir, services={"sabnzbd"})
            self.assertEqual(disc_ww, {})
            self.assertTrue(any("world-writable" in w for w in warns_ww), warns_ww)

            # Symlinked config.xml refused
            real_xml = root / "outside.xml"
            real_xml.write_text(f"<Config><ApiKey>{rad_key}</ApiKey></Config>", encoding="utf-8")
            (rad_dir / "config.xml").unlink()
            os.symlink(real_xml, rad_dir / "config.xml")
            disc_sym, _, warns_sym = bootstrap_stack.discover_local_api_keys(cfg_dir, services={"radarr"})
            self.assertEqual(disc_sym, {})
            self.assertTrue(any("symlink" in w for w in warns_sym), warns_sym)

            # Outside authorized root refused
            disc_out, _, warns_out = bootstrap_stack.discover_local_api_keys(
                cfg_dir, services={"prowlarr"}, authorized_root=root / "other-root"
            )
            self.assertEqual(disc_out, {})
            self.assertTrue(any("outside authorized root" in w for w in warns_out), warns_out)

            # Manual .env key wins and save_discovered_keys_to_env writes 0600 without overwriting existing keys
            env_file = root / ".env"
            manual_key = "manual_override_key_99999999"
            env_file.write_text(f"PROWLARR_API_KEY={manual_key}\nSABNZBD_API_KEY=\n", encoding="utf-8")
            added = bootstrap_stack.save_discovered_keys_to_env(
                env_file,
                {"PROWLARR_API_KEY": pro_key, "SABNZBD_API_KEY": sab_key},
                bootstrap_stack.load_env_file(env_file),
            )
            self.assertEqual(added, ["SABNZBD_API_KEY"])
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
            env_text = env_file.read_text(encoding="utf-8")
            self.assertIn(f"PROWLARR_API_KEY={manual_key}", env_text)
            self.assertIn(f"SABNZBD_API_KEY={sab_key}", env_text)

    def test_prowlarr_apps_zero_indexers_idempotent_and_unselected_profiles(self) -> None:
        prowlarr_key = "prowlarr_synth_key_123456"
        radarr_key = "radarr_synth_key_123456"
        sonarr_key = "sonarr_synth_key_123456"
        p_apps: list[dict] = [{"id": 9, "name": "ExistingCustom", "implementation": "Radarr"}]
        p_calls: list[tuple[str, str]] = []

        class ProwlarrHandler(BaseHTTPRequestHandler):
            def _send(self, code: int, body: object) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                p_calls.append(("GET", self.path))
                if self.headers.get("X-Api-Key") != prowlarr_key:
                    self._send(401, {"error": "unauth"})
                    return
                if self.path == "/api/v1/applications":
                    self._send(200, p_apps)
                elif self.path == "/api/v1/appprofile":
                    self._send(200, [{"id": 1, "name": "Standard"}])
                else:
                    self._send(404, {})

            def do_POST(self) -> None:  # noqa: N802
                p_calls.append(("POST", self.path))
                if self.headers.get("X-Api-Key") != prowlarr_key:
                    self._send(401, {"error": "unauth"})
                    return
                ln = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(ln).decode("utf-8"))
                p_apps.append({"id": len(p_apps) + 1, **body})
                self._send(201, body)

            def log_message(self, _fmt: str, *_args: object) -> None:
                return

        srv = HTTPServer(("127.0.0.1", 0), ProwlarrHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            env = {
                "PROWLARR_URL": f"http://127.0.0.1:{port}",
                "PROWLARR_API_KEY": prowlarr_key,
                "RADARR_API_KEY": radarr_key,
                "SONARR_API_KEY": sonarr_key,
            }
            # 1. Unselected usenet profile makes 0 calls to Prowlarr; requests returns honest manual step
            scoped = bootstrap_stack.run_bootstrap(env, apply=False, profiles={"requests"})
            self.assertEqual(p_calls, [])
            self.assertEqual(scoped["actions"][0]["service"], "seerr")
            self.assertEqual(scoped["actions"][0]["status"], "manual_step_required")

            # 2. Apply creates ONLY Sonarr (existing custom Radarr app untouched!), 0 indexer calls
            pa1, pe1 = bootstrap_stack._plan_and_apply_prowlarr(
                base_url=f"http://127.0.0.1:{port}",
                api_key=prowlarr_key,
                prowlarr_internal_url="http://prowlarr:9696",
                targets=[("radarr", "http://radarr:7878", radarr_key), ("sonarr", "http://sonarr:8989", sonarr_key)],
                apply=True,
                client=bootstrap_stack.HttpClient(),
            )
            self.assertEqual(pe1, [])
            self.assertFalse(any("/indexer" in path for _, path in p_calls))
            self.assertEqual({a["target"]: a["status"] for a in pa1}, {"Radarr": "exists", "Sonarr": "created"})

            # 3. Second apply performs 0 new POSTs
            posts_before = sum(1 for m, _ in p_calls if m == "POST")
            pa2, pe2 = bootstrap_stack._plan_and_apply_prowlarr(
                base_url=f"http://127.0.0.1:{port}",
                api_key=prowlarr_key,
                prowlarr_internal_url="http://prowlarr:9696",
                targets=[("radarr", "http://radarr:7878", radarr_key), ("sonarr", "http://sonarr:8989", sonarr_key)],
                apply=True,
                client=bootstrap_stack.HttpClient(),
            )
            self.assertEqual(pe2, [])
            self.assertEqual(sum(1 for m, _ in p_calls if m == "POST"), posts_before)
            self.assertEqual({a["status"] for a in pa2}, {"exists"})

            # 4. Partial failure isolation: Radarr succeeds even when Prowlarr returns 401
            r_state = _FakeArrState()
            r_srv, r_url = _start_fake_arr(r_state, radarr_key)
            try:
                part = bootstrap_stack.run_bootstrap(
                    {
                        "RADARR_URL": r_url,
                        "RADARR_API_KEY": radarr_key,
                        "PROWLARR_URL": f"http://127.0.0.1:{port}",
                        "PROWLARR_API_KEY": "wrong_prowlarr_key_1234",
                    },
                    apply=True,
                )
                self.assertFalse(part["ok"])
                self.assertTrue(any(e.startswith("prowlarr:") for e in part["errors"]))
                self.assertTrue(any(a["service"] == "radarr" and a["status"] == "created" for a in part["actions"]))
                self.assertNotIn("wrong_prowlarr_key_1234", json.dumps(part))
            finally:
                r_srv.shutdown()
                r_srv.server_close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_redirect_ssrf_recovery_gate_yes_gate_and_de_en_parity(self) -> None:
        class RedirHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(302)
                self.send_header("Location", "http://example.invalid/steal")
                self.end_headers()

            def log_message(self, _fmt: str, *_args: object) -> None:
                return

        srv = HTTPServer(("127.0.0.1", 0), RedirHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            secret = "must_not_leak_on_redirect_12345"
            res = bootstrap_stack.run_bootstrap(
                {"RADARR_URL": f"http://127.0.0.1:{port}", "RADARR_API_KEY": secret},
                apply=True,
            )
            self.assertFalse(res["ok"])
            self.assertTrue(any("HTTP 302" in e for e in res["errors"]), res["errors"])
            self.assertNotIn(secret, json.dumps(res))
        finally:
            srv.shutdown()
            srv.server_close()

        # External URLs rejected (SSRF protection)
        ext = bootstrap_stack.run_bootstrap(
            {"RADARR_URL": "https://evil.example.com", "RADARR_API_KEY": "synth_key_123456"},
            apply=False,
        )
        self.assertFalse(ext["ok"])
        self.assertTrue(any("rejected" in e for e in ext["errors"]), ext["errors"])

        # CLI safety gates: incomplete recovery blocks with exit 2; non-interactive --apply requires --yes
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_f = root / ".env"
            env_f.write_text("", encoding="utf-8")
            state_f = root / "state.json"
            rec_f = ic.recovery_path_for(state_f)
            rec_f.write_text(json.dumps({"install_in_progress": True, "phase": "env_written"}), encoding="utf-8")

            buf_rec = io.StringIO()
            with mock.patch("sys.stdout", buf_rec):
                rc_rec = bootstrap_stack.main(["--env-file", str(env_f), "--state-file", str(state_f), "--dry-run"])
            self.assertEqual(rc_rec, 2)

            rec_f.unlink()
            buf_no_yes = io.StringIO()
            with mock.patch("sys.stdout", buf_no_yes), mock.patch("sys.stdin.isatty", return_value=False):
                rc_yes = bootstrap_stack.main(["--env-file", str(env_f), "--apply"])
            self.assertEqual(rc_yes, 2)

            # JSON parity across EN/DE + DE human summary
            out_en, out_de, out_de_h = io.StringIO(), io.StringIO(), io.StringIO()
            with mock.patch("sys.stdout", out_en):
                rc1 = bootstrap_stack.main(["--env-file", str(env_f), "--profiles", "requests,media-management", "--lang", "en", "--json"])
            with mock.patch("sys.stdout", out_de):
                rc2 = bootstrap_stack.main(["--env-file", str(env_f), "--profiles", "requests,media-management", "--lang", "de", "--json"])
            with mock.patch("sys.stdout", out_de_h):
                rc3 = bootstrap_stack.main(["--env-file", str(env_f), "--profiles", "requests,media-management", "--lang", "de", "--human"])
            self.assertEqual((rc1, rc2, rc3), (0, 0, 0))
            self.assertEqual(json.loads(out_en.getvalue()), json.loads(out_de.getvalue()))
            self.assertIn("Lokale API-Verdrahtung", out_de_h.getvalue())
            self.assertIn("Seerr erfordert zuerst", out_de_h.getvalue())

    def test_disable_proxy_ports_summary_and_plan_hash(self) -> None:
        # Invalid port strings fail closed
        with self.assertRaises(ValueError):
            bootstrap_stack.resolve_service_ports({"RADARR_PORT": "not-a-port"})
        with self.assertRaises(ValueError):
            bootstrap_stack.resolve_service_ports({"SONARR_PORT": "70000"})
        ports = bootstrap_stack.resolve_service_ports({"RADARR_PORT": "17878"})
        self.assertEqual(ports["radarr"], 17878)
        self.assertEqual(ports["prowlarr"], 9696)

        # Even with a poisoned HTTP_PROXY env var, loopback calls bypass proxies completely
        state = _FakeArrState()
        srv, url = _start_fake_arr(state, "proxy-safe-key-123")
        try:
            with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9"}, clear=False):
                res = bootstrap_stack.run_bootstrap({"RADARR_URL": url, "RADARR_API_KEY": "proxy-safe-key-123"}, apply=False)
            self.assertTrue(res["ok"], res)
            self.assertEqual(bootstrap_stack.summarize_bootstrap_actions(res)["planned"], 4)
            h1 = bootstrap_stack.compute_bootstrap_plan_sha256(res, profiles={"media-management"}, discover_keys=False)
            h2 = bootstrap_stack.compute_bootstrap_plan_sha256(res, profiles={"media-management"}, discover_keys=False)
            h3 = bootstrap_stack.compute_bootstrap_plan_sha256(res, profiles={"media-management"}, discover_keys=True)
            self.assertEqual(h1, h2)
            self.assertNotEqual(h1, h3)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_eacces_subuid_diagnosis_and_sanitized_http_400_causes(self) -> None:
        import errno
        from toolkit.http_client import _classify_safe_http_error_detail

        # EACCES must NOT be misreported as a symlink
        msg_eacces = bootstrap_stack._describe_open_oserror(PermissionError(errno.EACCES, "denied"), "sabnzbd/sabnzbd.ini")
        self.assertIn("permission denied", msg_eacces.lower())
        self.assertNotIn("symlink", msg_eacces.lower())
        msg_eloop = bootstrap_stack._describe_open_oserror(OSError(errno.ELOOP, "loop"), "radarr/config.xml")
        self.assertIn("symlink", msg_eloop.lower())

        # Sanitized HTTP 400/403 causes never echo embedded upstream API keys
        raw_unwritable = b'[{"errorMessage":"Folder /data/media/movies is not writable by user abc apiKey=LEAK_ME_999"}]'
        c_unw = _classify_safe_http_error_detail(400, raw_unwritable)
        self.assertIn("not writable", c_unw)
        self.assertNotIn("LEAK_ME_999", c_unw)
        self.assertEqual(bootstrap_stack.classify_bootstrap_hint(c_unw), "unwritable")

        raw_wl = b'HTTP 403 hostname verification failed host_whitelist key=LEAK_ME_888'
        c_wl = _classify_safe_http_error_detail(400, raw_wl)
        self.assertIn("host_whitelist", c_wl)
        self.assertNotIn("LEAK_ME_888", c_wl)
        self.assertEqual(bootstrap_stack.classify_bootstrap_hint(c_wl), "host_whitelist")

        # Subuid detection stays fail-closed on owner mismatch
        self.assertIn("warnings", bootstrap_stack.summarize_bootstrap_actions({"actions": [], "warnings": ["w1"]}))
        self.assertEqual(bootstrap_stack.summarize_bootstrap_actions({"actions": [], "warnings": ["w1"]})["warnings"], 1)

        # German localization of structured HTTP 400 causes and discovery warnings preserves zero secret leakage
        de_unw = bootstrap_stack._localize_note(c_unw, "de")
        self.assertIn("nicht beschreibbar", de_unw)
        self.assertNotIn("LEAK_ME_999", de_unw)
        de_wl = bootstrap_stack._localize_note(c_wl, "de")
        self.assertIn("hat den Hostnamen 'sabnzbd' abgelehnt", de_wl)
        self.assertNotIn("LEAK_ME_888", de_wl)
        de_cat = bootstrap_stack._localize_note("HTTP 400: configured category missing in download client", "de")
        self.assertIn("konfigurierte Kategorie fehlt", de_cat)
        de_subuid = bootstrap_stack._localize_note(
            "unexpected owner uid=524788 (mapped into local subuid range 524288..1074266111; "
            "likely rootless Docker user-namespace mapping — owner check stays fail-closed; enter API keys locally in 0600 .env): radarr/config.xml",
            "de",
        )
        self.assertIn("unerwarteter Eigentümer uid=524788", de_subuid)
        self.assertIn("Subuid-Bereich 524288..1074266111", de_subuid)
        self.assertIn("radarr/config.xml", de_subuid)
        de_eacces = bootstrap_stack._localize_note(msg_eacces, "de")
        self.assertIn("Zugriff verweigert (EACCES)", de_eacces)
        self.assertIn("sabnzbd/sabnzbd.ini", de_eacces)
        self.assertNotIn("symlink", de_eacces.lower())
        de_fail_rd = bootstrap_stack._localize_note("radarr: failed reading tags (HTTP 401)", "de")
        self.assertEqual(de_fail_rd, "radarr: Lesefehler bei tags (HTTP 401)")

    def test_cli_loopback_respects_custom_env_ports_priority_and_validation(self) -> None:
        import subprocess

        rad_state = _FakeArrState()
        son_state = _FakeArrState()
        rad_srv, rad_url = _start_fake_arr(rad_state, "synth-rad-key-port")
        son_srv, son_url = _start_fake_arr(son_state, "synth-son-key-port")
        rad_port = rad_srv.server_address[1]
        son_port = son_srv.server_address[1]
        try:
            with tempfile.TemporaryDirectory() as td:
                env_file = Path(td) / "custom.env"
                # Deliberately set container-only URLs alongside non-default host ports:
                # --loopback MUST target 127.0.0.1:<RADARR_PORT>/<SONARR_PORT> while keeping
                # in-container service URLs inside planned payloads on internal ports!
                env_file.write_text(
                    f"RADARR_PORT={rad_port}\n"
                    f"SONARR_PORT={son_port}\n"
                    "RADARR_URL=http://radarr:7878\n"
                    "SONARR_URL=http://sonarr:8989\n"
                    "RADARR_API_KEY=synth-rad-key-port\n"
                    "SONARR_API_KEY=synth-son-key-port\n"
                    "SABNZBD_API_KEY=synth-sab-key-port\n"
                    "JELLYFIN_API_KEY=synth-jf-key-port\n",
                    encoding="utf-8",
                )
                clean_env = {k: v for k, v in os.environ.items() if not k.endswith("_PORT") and not k.endswith("_URL")}
                cp = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "scripts" / "bootstrap_stack.py"),
                        "--env-file", str(env_file),
                        "--loopback", "--dry-run", "--json",
                    ],
                    env=clean_env,
                    text=True,
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
                rep = json.loads(cp.stdout)
                self.assertTrue(rep["ok"], rep)
                self.assertEqual(set(rep["configured_services"]), {"radarr", "sonarr"})
                self.assertEqual(rad_state.posts, [])
                self.assertEqual(son_state.posts, [])
                self.assertNotIn("synth-rad-key-port", cp.stdout)

                # Confirm default-port control (no *_PORT in env) uses DEFAULT_SERVICE_PORTS
                self.assertEqual(bootstrap_stack.resolve_service_ports({})["radarr"], 7878)
                self.assertEqual(bootstrap_stack.resolve_service_ports({})["sonarr"], 8989)

                # Confirm shell env override wins over --env-file when use_os_env=True,
                # while Web Panel mode (use_os_env=False) stays strictly .env-scoped!
                with mock.patch.dict(os.environ, {"RADARR_PORT": str(rad_port)}, clear=False):
                    self.assertEqual(
                        bootstrap_stack.resolve_service_ports({"RADARR_PORT": "19999"}, use_os_env=True)["radarr"],
                        rad_port,
                    )
                    self.assertEqual(
                        bootstrap_stack.resolve_service_ports({"RADARR_PORT": "19999"}, use_os_env=False)["radarr"],
                        19999,
                    )

                # Confirm invalid port fails closed (exit 2) without leaking secret values
                bad_env = Path(td) / "bad.env"
                bad_env.write_text("RADARR_PORT=notaport\nRADARR_API_KEY=LEAK_PORT_SECRET\n", encoding="utf-8")
                cp_bad = subprocess.run(
                    [sys.executable, str(REPO_ROOT / "scripts" / "bootstrap_stack.py"), "--env-file", str(bad_env), "--loopback", "--dry-run", "--json"],
                    env=clean_env,
                    text=True,
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(cp_bad.returncode, 2, cp_bad.stdout + cp_bad.stderr)
                self.assertNotIn("LEAK_PORT_SECRET", cp_bad.stdout + cp_bad.stderr)
                self.assertIn("RADARR_PORT", cp_bad.stdout)

                # Confirm in-container URLs inside _plan_and_apply_arr payload stay internal (never host-remapped)
                captured: list[tuple[str, dict]] = []
                rep_int = bootstrap_stack.run_bootstrap(
                    {
                        "RADARR_PORT": str(rad_port),
                        "RADARR_API_KEY": "synth-rad-key-port",
                        "SABNZBD_PORT": "38080",
                        "SABNZBD_API_KEY": "synth-sab-key-port",
                        "JELLYFIN_PORT": "38096",
                        "JELLYFIN_API_KEY": "synth-jf-key-port",
                    },
                    apply=True,
                    use_loopback=True,
                    use_os_env=False,
                    force_internal_urls=True,
                )
                self.assertTrue(rep_int["ok"], rep_int)
                dl_posts = [b for path, b in rad_state.posts if path == "/api/v3/downloadclient"]
                nf_posts = [b for path, b in rad_state.posts if path == "/api/v3/notification"]
                self.assertEqual(len(dl_posts), 1)
                self.assertEqual(len(nf_posts), 1)
                dl_fields = {f["name"]: f["value"] for f in dl_posts[0]["fields"]}
                nf_fields = {f["name"]: f["value"] for f in nf_posts[0]["fields"]}
                self.assertEqual((dl_fields["host"], dl_fields["port"]), ("sabnzbd", 8080))
                self.assertEqual((nf_fields["host"], nf_fields["port"]), ("jellyfin", 8096))
                _ = captured
        finally:
            rad_srv.shutdown(); rad_srv.server_close()
            son_srv.shutdown(); son_srv.server_close()

    def test_duplicate_host_port_conflict_blocks_before_requests_and_ignores_inactive_profiles(self) -> None:
        import subprocess

        state = _FakeArrState()
        srv, _url = _start_fake_arr(state, "synth-conflict-key")
        port = srv.server_address[1]
        try:
            with tempfile.TemporaryDirectory() as td:
                env_file = Path(td) / "dup.env"
                env_file.write_text(
                    f"RADARR_PORT={port}\nSONARR_PORT={port}\n"
                    "RADARR_API_KEY=synth-conflict-key\nSONARR_API_KEY=synth-conflict-key\n",
                    encoding="utf-8",
                )
                clean_env = {k: v for k, v in os.environ.items() if not k.endswith("_PORT") and not k.endswith("_URL")}
                for lang, expected in (("en", "Host port conflict"), ("de", "Host-Port-Konflikt")):
                    cp = subprocess.run(
                        [
                            sys.executable, str(REPO_ROOT / "scripts" / "bootstrap_stack.py"),
                            "--env-file", str(env_file), "--profiles", "media-management",
                            "--loopback", "--dry-run", "--human", "--lang", lang,
                        ],
                        env=clean_env, text=True, capture_output=True, timeout=20,
                    )
                    self.assertEqual(cp.returncode, 2, cp.stdout + cp.stderr)
                    self.assertIn(expected, cp.stderr)
                cp_json = subprocess.run(
                    [
                        sys.executable, str(REPO_ROOT / "scripts" / "bootstrap_stack.py"),
                        "--env-file", str(env_file), "--profiles", "media-management",
                        "--loopback", "--dry-run", "--json",
                    ],
                    env=clean_env, text=True, capture_output=True, timeout=20,
                )
                self.assertEqual(cp_json.returncode, 2)
                self.assertIn("Host port conflict", json.loads(cp_json.stdout)["error"])
                # Zero HTTP requests made when conflicting
                self.assertEqual(state.posts, [])

                # Inactive usenet profile port matching active radarr port must NOT block
                rep_ok = bootstrap_stack.run_bootstrap(
                    {
                        "RADARR_PORT": str(port),
                        "SONARR_PORT": str(port + 1 if port < 65535 else port - 1),
                        "PROWLARR_PORT": str(port),
                        "RADARR_API_KEY": "synth-conflict-key",
                    },
                    profiles={"media-management"},
                    use_loopback=True,
                    use_os_env=False,
                    apply=False,
                )
                self.assertTrue(any(a["service"] == "radarr" for a in rep_ok["actions"]))
                self.assertNotIn("prowlarr", rep_ok["configured_services"])
        finally:
            srv.shutdown(); srv.server_close()

    def test_key_parser_errors_never_leak_xml_tags_content_or_markers(self) -> None:
        import subprocess

        marker_root = "MARKER_ROOT_TAG_9911"
        marker_body = "MARKER_BODY_SECRET_9922"
        marker_bad_key = "MARKER_BAD_KEY_9933!"
        marker_sab = "MARKER_SAB_BAD_9944!"
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "config"
            rad_dir = cfg_dir / "radarr"
            son_dir = cfg_dir / "sonarr"
            pro_dir = cfg_dir / "prowlarr"
            sab_dir = cfg_dir / "sabnzbd"
            for d in (rad_dir, son_dir, pro_dir, sab_dir):
                d.mkdir(parents=True)
            # 1. Unexpected XML root tag containing marker secret
            (rad_dir / "config.xml").write_text(
                f"<{marker_root}><ApiKey>{marker_body}</ApiKey></{marker_root}>", encoding="utf-8"
            )
            # 2. Invalid XML syntax containing marker secret
            (son_dir / "config.xml").write_text(f"<Config><ApiKey>{marker_body}", encoding="utf-8")
            # 3. Rejected ApiKey format containing marker
            (pro_dir / "config.xml").write_text(f"<Config><ApiKey>{marker_bad_key}</ApiKey></Config>", encoding="utf-8")
            # 4. Rejected sabnzbd.ini format containing marker
            (sab_dir / "sabnzbd.ini").write_text(f"api_key = {marker_sab}\n", encoding="utf-8")

            disc, names, warns = bootstrap_stack.discover_local_api_keys(
                cfg_dir, services={"radarr", "sonarr", "prowlarr", "sabnzbd"}
            )
            self.assertEqual(disc, {})
            self.assertEqual(names, [])
            self.assertEqual(len(warns), 4)
            joined = "\n".join(warns)
            for m in (marker_root, marker_body, marker_bad_key, marker_sab):
                self.assertNotIn(m, joined)
            self.assertIn("unexpected XML root tag", joined)
            self.assertIn("invalid XML syntax", joined)
            self.assertIn("API key format rejected", joined)
            self.assertIn("SABnzbd API key format rejected", joined)

            # Verify CLI human (EN/DE) and JSON outputs leak zero marker secrets
            env_file = Path(td) / "empty.env"
            env_file.write_text("", encoding="utf-8")
            for extra in (["--json"], ["--human", "--lang", "en"], ["--human", "--lang", "de"]):
                cp = subprocess.run(
                    [
                        sys.executable, str(REPO_ROOT / "scripts" / "bootstrap_stack.py"),
                        "--env-file", str(env_file), "--discover-keys",
                        "--config-dir", str(cfg_dir),
                        "--profiles", "media-management,usenet",
                        "--loopback", "--dry-run", *extra,
                    ],
                    text=True, capture_output=True, timeout=20,
                )
                self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
                out = cp.stdout + cp.stderr
                for m in (marker_root, marker_body, marker_bad_key, marker_sab):
                    self.assertNotIn(m, out)

            # Legitimate discovery still works unchanged
            (rad_dir / "config.xml").write_text("<Config><ApiKey>validSynthRadKey1234</ApiKey></Config>", encoding="utf-8")
            disc_ok, names_ok, _ = bootstrap_stack.discover_local_api_keys(cfg_dir, services={"radarr"})
            self.assertEqual(names_ok, ["RADARR_API_KEY"])
            self.assertEqual(disc_ok["RADARR_API_KEY"], "validSynthRadKey1234")

    def test_bazarr_multisegment_yaml_key_discovery_and_i18n(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "config"
            baz_cfg_dir = cfg_dir / "bazarr" / "config"
            baz_cfg_dir.mkdir(parents=True)
            sample_tok = "baz_sample_0123456789abcdef"
            other_tok = "other_section_999999"
            (baz_cfg_dir / "config.yaml").write_text(
                "\n".join([
                    "jellyfin:",
                    f"  apikey: {other_tok}",
                    "auth:",
                    f"  apikey: '{sample_tok}'",
                    "  type: null",
                    "radarr:",
                    f"  apikey: {other_tok}",
                    "",
                ]),
                encoding="utf-8",
            )
            disc, names, warns = bootstrap_stack.discover_local_api_keys(cfg_dir, services={"bazarr"}, authorized_root=root)
            self.assertEqual(warns, [])
            self.assertEqual(names, ["BAZARR_API_KEY"])
            self.assertEqual(disc["BAZARR_API_KEY"], sample_tok)

            # Reject bad format without echoing marker
            bad_fmt = "bad!baz@sample"
            (baz_cfg_dir / "config.yaml").write_text(f"auth:\n  apikey: {bad_fmt}\n", encoding="utf-8")
            disc_b, _, warns_b = bootstrap_stack.discover_local_api_keys(cfg_dir, services={"bazarr"}, authorized_root=root)
            self.assertEqual(disc_b, {})
            self.assertTrue(any("Bazarr API key format rejected" in w for w in warns_b))
            self.assertNotIn(bad_fmt, json.dumps(warns_b))

            # Reject symlinked intermediate directory (`bazarr/config`)
            outside = root / "outside"
            outside.mkdir()
            (outside / "config.yaml").write_text(f"auth:\n  apikey: {sample_tok}\n", encoding="utf-8")
            (baz_cfg_dir / "config.yaml").unlink()
            baz_cfg_dir.rmdir()
            os.symlink(outside, baz_cfg_dir)
            disc_s, _, warns_s = bootstrap_stack.discover_local_api_keys(cfg_dir, services={"bazarr"}, authorized_root=root)
            self.assertEqual(disc_s, {})
            # Linux returns ENOTDIR ("not a directory") or ELOOP ("symlink") for O_DIRECTORY|O_NOFOLLOW on dir symlinks
            self.assertTrue(any(("symlink" in w.lower() or "not a directory" in w.lower()) for w in warns_s), warns_s)

            # Verify German localization for new Block C messages
            de_wl = bootstrap_stack._localize_note(
                bootstrap_stack._msg("sab_whitelist_missing", "en", host="sabnzbd"), "de"
            )
            self.assertIn("enthält 'sabnzbd' nicht", de_wl)
            self.assertIn("--sab-allow-internal-host", de_wl)
            de_bz = bootstrap_stack._localize_note(bootstrap_stack._msg("bazarr_manual", "en"), "de")
            self.assertIn("SERVICE_SETUP.de.md", de_bz)
            de_mt = bootstrap_stack._localize_note(bootstrap_stack._msg("maintainerr_manual", "en"), "de")
            self.assertIn("SERVICE_SETUP.de.md", de_mt)

    def test_localize_note_config_dir_outside_root_linear_and_edge_cases(self) -> None:
        import time

        # Legitimate EN passthrough stays untouched
        en_msg = "CONFIG_DIR /srv/other/config is outside authorized root /srv/media; key discovery refused."
        self.assertEqual(bootstrap_stack._localize_note(en_msg, "en"), en_msg)

        # Legitimate DE translation (including spaces and unicode paths)
        de_msg = bootstrap_stack._localize_note(
            "CONFIG_DIR /mnt/daten ordner/bücher is outside authorized root /mnt/sicher/root; key discovery refused.",
            "de",
        )
        self.assertEqual(
            de_msg,
            "CONFIG_DIR /mnt/daten ordner/bücher liegt außerhalb des autorisierten Root-Verzeichnisses "
            "/mnt/sicher/root; Key-Discovery verweigert.",
        )

        # Repeated separator matches last occurrence (same greedy semantics as original regex)
        dup_msg = "CONFIG_DIR /a is outside authorized root /b is outside authorized root /c; key discovery refused."
        self.assertEqual(
            bootstrap_stack._localize_note(dup_msg, "de"),
            "CONFIG_DIR /a is outside authorized root /b liegt außerhalb des autorisierten Root-Verzeichnisses "
            "/c; Key-Discovery verweigert.",
        )

        # Empty sides stay untouched (no false rewrite)
        for edge in (
            "CONFIG_DIR  is outside authorized root /srv/root; key discovery refused.",
            "CONFIG_DIR /srv/cfg is outside authorized root ; key discovery refused.",
            "CONFIG_DIR /srv/cfg is outside authorized root /srv/root",
        ):
            self.assertEqual(bootstrap_stack._localize_note(edge, "de"), edge)

        # Adversarial polynomial-ReDoS input (CodeQL #17) finishes strictly in linear time
        adv_no_suffix = "CONFIG_DIR " + "a is outside authorized root " * 5000 + "a"
        t0 = time.monotonic()
        self.assertEqual(bootstrap_stack._localize_note(adv_no_suffix, "de"), adv_no_suffix)
        self.assertLess(time.monotonic() - t0, 0.2)

        adv_with_suffix = adv_no_suffix + "; key discovery refused."
        t1 = time.monotonic()
        adv_de = bootstrap_stack._localize_note(adv_with_suffix, "de")
        self.assertLess(time.monotonic() - t1, 0.2)
        self.assertIn("liegt außerhalb des autorisierten Root-Verzeichnisses a; Key-Discovery verweigert.", adv_de)


if __name__ == "__main__":
    unittest.main()
