"""Isolated regression tests for Jellyfin 12.4.0 auth headers & EnableRealtimeMonitor checks."""

from __future__ import annotations

import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import bootstrap_stack  # noqa: E402
import container_update_report as cur  # noqa: E402
import host_maintenance as hm  # noqa: E402
import install as install_cli  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402
from toolkit import installer_doctor as doctor  # noqa: E402
from toolkit.sync_clients import JellyfinApiClient, summarize_library_realtime_monitoring  # noqa: E402


class _FakeJellyfinState:
    def __init__(self, api_key: str, libraries: list[dict[str, object]]) -> None:
        self.api_key = api_key
        self.libraries = copy.deepcopy(libraries)
        self.status_override: int | None = None
        self.post_status_override: int | None = None
        self.calls: list[tuple[str, str, dict[str, str], object]] = []


def _start_fake_jellyfin(state: _FakeJellyfinState) -> tuple[ThreadingHTTPServer, str]:
    """Starts a loopback Jellyfin 12.4.0-strict server accepting ONLY Authorization: MediaBrowser Token."""

    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, obj: object) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization") or ""
            return auth == f'MediaBrowser Token="{state.api_key}"'

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Healthy")
                return
            state.calls.append(("GET", self.path, dict(self.headers), None))
            if not self._check_auth():
                self._send_json(401, {"error": "unauthorized"})
                return
            if state.status_override is not None:
                self._send_json(state.status_override, {"error": "boom"})
                return
            if self.path == "/Library/VirtualFolders":
                self._send_json(200, state.libraries)
                return
            if self.path == "/Sessions":
                self._send_json(200, [])
                return
            self._send_json(404, {})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body_raw = self.rfile.read(length) if length > 0 else b""
            body = json.loads(body_raw.decode("utf-8")) if body_raw else None
            state.calls.append(("POST", self.path, dict(self.headers), body))
            if not self._check_auth():
                self._send_json(401, {"error": "unauthorized"})
                return
            if state.post_status_override is not None:
                self._send_json(state.post_status_override, {"error": "update failed"})
                return
            if self.path == "/Library/VirtualFolders/LibraryOptions" and isinstance(body, dict):
                target_id = str(body.get("Id") or "")
                new_opts = body.get("LibraryOptions")
                if not isinstance(new_opts, dict):
                    self._send_json(400, {})
                    return
                for lib in state.libraries:
                    if str(lib.get("ItemId") or "") == target_id:
                        lib["LibraryOptions"] = copy.deepcopy(new_opts)
                        self.send_response(204)
                        self.end_headers()
                        return
                self._send_json(404, {})
                return
            self._send_json(404, {})

        def log_message(self, _fmt: str, *_args: object) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


class JellyfinRealtimeMonitorTests(unittest.TestCase):
    def test_maintenance_preflights_use_mediabrowser_authorization_header(self) -> None:
        jf_key = "synth_jf_header_token_001"
        seen_cur: list[dict[str, str]] = []
        seen_hm: list[dict[str, str]] = []

        def fake_get_cur(_url: str, headers: dict[str, str], _timeout: float) -> list[dict[str, object]]:
            seen_cur.append(dict(headers))
            return []

        def fake_get_hm(_url: str, headers: dict[str, str], _timeout: float) -> list[dict[str, object]]:
            seen_hm.append(dict(headers))
            return []

        res_cur = cur.run_preflight(
            {"JELLYFIN_API_KEY": jf_key},
            {
                "preflight": {
                    "min_mem_available_mib": 1,
                    "min_root_free_gib": 0,
                    "min_boot_free_mib": 0,
                    "require_jellyfin_idle": True,
                    "jellyfin_url": "http://127.0.0.1:8096",
                }
            },
            mount_check=lambda: (True, []),
            mem_available_mib=lambda: 4096,
            free_bytes_fn=lambda _p: 50 * 1024**3,
            list_procs=lambda: [],
            get_json=fake_get_cur,
        )
        self.assertTrue(res_cur.ok, res_cur.reasons)
        self.assertEqual(seen_cur, [{"Authorization": f'MediaBrowser Token="{jf_key}"'}])
        self.assertNotIn("X-Emby-Token", seen_cur[0])

        ok_hm, reasons_hm = hm.host_preflight(
            {"JELLYFIN_API_KEY": jf_key},
            {
                "preflight": {
                    "min_mem_available_mib": 1,
                    "min_root_free_gib": 0,
                    "min_boot_free_mib": 0,
                    "require_jellyfin_idle": True,
                    "jellyfin_url": "http://127.0.0.1:8096",
                }
            },
            get_json=fake_get_hm,
        )
        self.assertTrue(ok_hm, reasons_hm)
        self.assertEqual(seen_hm, [{"Authorization": f'MediaBrowser Token="{jf_key}"'}])
        self.assertNotIn("X-Emby-Token", seen_hm[0])

    def test_summarize_library_realtime_monitoring_states_and_redaction(self) -> None:
        self.assertEqual(summarize_library_realtime_monitoring(None)["status"], "unavailable")
        miss = summarize_library_realtime_monitoring([{"Name": "Music", "CollectionType": "music", "LibraryOptions": {"EnableRealtimeMonitor": False}}])
        self.assertEqual(miss["status"], "missing")
        self.assertTrue(miss["missing_movie_library"])
        self.assertTrue(miss["missing_tv_library"])
        self.assertEqual(miss["disabled_count"], 0)

        ok_sum = summarize_library_realtime_monitoring(
            [
                {"Name": "Movies", "CollectionType": "movies", "Locations": ["/private/host/path"], "LibraryOptions": {"EnableRealtimeMonitor": True}},
                {"Name": "Shows", "CollectionType": "tvshows", "Locations": ["/private/tv/path"], "LibraryOptions": {"EnableRealtimeMonitor": True}},
            ]
        )
        self.assertEqual(ok_sum["status"], "ok")
        self.assertEqual(ok_sum["disabled_count"], 0)
        self.assertNotIn("/private/host/path", json.dumps(ok_sum))

        att_sum = summarize_library_realtime_monitoring(
            [
                {"Name": "Movies", "CollectionType": "movies", "LibraryOptions": {"EnableRealtimeMonitor": False}},
                {"Name": "Shows", "CollectionType": "tvshows", "LibraryOptions": {}},
            ]
        )
        self.assertEqual(att_sum["status"], "attention")
        self.assertEqual(att_sum["disabled_count"], 1)
        self.assertEqual(att_sum["unknown_count"], 1)

    def test_doctor_reports_jellyfin_monitoring_read_only_and_handles_errors(self) -> None:
        jf_key = "synth_doctor_secret_token_987"
        libs = [
            {"Name": "Movies", "CollectionType": "movies", "ItemId": "lib-1", "LibraryOptions": {"EnableRealtimeMonitor": False}},
            {"Name": "Series", "CollectionType": "tvshows", "ItemId": "lib-2", "LibraryOptions": {"EnableRealtimeMonitor": True}},
        ]
        state = _FakeJellyfinState(jf_key, libs)
        srv, jf_url = _start_fake_jellyfin(state)
        jf_port = int(jf_url.rsplit(":", 1)[1])
        try:
            with tempfile.TemporaryDirectory() as td:
                t = Path(td)
                schema = ic.load_schema()
                env_ex = REPO_ROOT / ".env.example"
                env_file = t / ".env"
                state_file = t / "state.json"
                data_dir = t / "data"
                media_dir = t / "media"
                data_dir.mkdir()
                media_dir.mkdir()
                (data_dir / "media").mkdir()
                (data_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
                (media_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
                cfg = ic.default_config(schema)
                cfg["base"]["data_root"] = str(data_dir)
                cfg["base"]["media_dir"] = str(media_dir)
                cfg["base"]["mount_guard_require_separate_device"] = False
                cfg["base"]["bind_address"] = "127.0.0.1"
                ic.apply_plan(
                    cfg,
                    schema,
                    env_example=env_ex,
                    env_output=env_file,
                    state_output=state_file,
                    dry_run=False,
                    allow_overwrite=True,
                    run_host_setup=False,
                )
                env_file.write_text(
                    env_file.read_text(encoding="utf-8")
                    + f"\nJELLYFIN_PORT={jf_port}\nJELLYFIN_API_KEY={jf_key}\n",
                    encoding="utf-8",
                )
                env_file.chmod(0o600)

                def fake_runner(cmd: list[str], **_kwargs: object) -> mock.Mock:
                    m = mock.Mock(returncode=0, stdout="", stderr="")
                    if cmd[:3] == ["docker", "ps", "-a"]:
                        return m
                    if cmd[:3] == ["docker", "network", "inspect"]:
                        return mock.Mock(returncode=1, stdout="", stderr="Error response from daemon: network not found")
                    if "ps" in cmd and "--format" in cmd:
                        m.stdout = json.dumps({"Service": "jellyfin", "State": "running", "Health": "healthy"})
                    elif "version" in cmd:
                        m.stdout = "2.40.0"
                    elif "info" in cmd:
                        m.stdout = "27.0.0"
                    return m

                rep = doctor.run_doctor(
                    schema=schema,
                    env_example=env_ex,
                    env_output=env_file,
                    state_output=state_file,
                    runner=fake_runner,
                    which=lambda _n: "/usr/bin/docker",
                )
                self.assertEqual(rep["install_state"], "healthy", rep)
                jf_rep = rep["jellyfin_libraries"]
                self.assertEqual(jf_rep["status"], "attention")
                self.assertEqual(jf_rep["disabled_count"], 1)
                self.assertTrue(any("EnableRealtimeMonitor=false" in w for w in rep["warnings"]))
                self.assertNotIn(jf_key, json.dumps(rep))
                self.assertFalse(any(c[0] == "POST" for c in state.calls))

                # DE human rendering localizes the section cleanly
                buf = io.StringIO()
                with redirect_stdout(buf):
                    install_cli._print_doctor_report(rep, schema=schema, lang="de")
                rendered_de = buf.getvalue()
                self.assertIn("Jellyfin-Echtzeitüberwachung pro Bibliothek", rendered_de)
                self.assertIn("Movies (movies): EnableRealtimeMonitor=false", rendered_de)
                self.assertIn("Series (tvshows): EnableRealtimeMonitor=true", rendered_de)
                self.assertNotIn(jf_key, rendered_de)

                # Missing API key -> skipped_no_key with zero new requests
                calls_before = len(state.calls)
                env_file.write_text(
                    f"BIND_ADDRESS=127.0.0.1\nJELLYFIN_PORT={jf_port}\nDATA_ROOT={data_dir}\nMEDIA_DIR={media_dir}\nMOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false\n",
                    encoding="utf-8",
                )
                rep_nokey = doctor.run_doctor(
                    schema=schema,
                    env_example=env_ex,
                    env_output=env_file,
                    state_output=state_file,
                    runner=fake_runner,
                    which=lambda _n: "/usr/bin/docker",
                )
                self.assertEqual(rep_nokey["jellyfin_libraries"]["status"], "skipped_no_key")
                self.assertEqual(len(state.calls), calls_before)

                # API error (500) -> unavailable warning, zero secret leak, still healthy container state
                state.status_override = 500
                env_file.write_text(
                    f"BIND_ADDRESS=127.0.0.1\nJELLYFIN_PORT={jf_port}\nJELLYFIN_API_KEY={jf_key}\nDATA_ROOT={data_dir}\nMEDIA_DIR={media_dir}\nMOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false\n",
                    encoding="utf-8",
                )
                rep_err = doctor.run_doctor(
                    schema=schema,
                    env_example=env_ex,
                    env_output=env_file,
                    state_output=state_file,
                    runner=fake_runner,
                    which=lambda _n: "/usr/bin/docker",
                )
                self.assertEqual(rep_err["jellyfin_libraries"]["status"], "unavailable")
                self.assertNotIn(jf_key, json.dumps(rep_err))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_bootstrap_opt_in_realtime_monitor_preserves_options_and_is_idempotent(self) -> None:
        jf_key = "synth_bs_secret_token_456"
        orig_opts = {
            "EnableRealtimeMonitor": False,
            "SaveLocalMetadata": True,
            "MetadataSavers": ["Nfo"],
            "AutomaticRefreshIntervalDays": 30,
            "PathInfos": [{"Path": "/data/media/movies"}],
        }
        state = _FakeJellyfinState(
            jf_key,
            [
                {
                    "Name": "Movies",
                    "CollectionType": "movies",
                    "ItemId": "jf-mov-1",
                    "LibraryOptions": orig_opts,
                },
                {
                    "Name": "NoId",
                    "CollectionType": "tvshows",
                    "LibraryOptions": {"EnableRealtimeMonitor": False},
                },
            ],
        )
        srv, jf_url = _start_fake_jellyfin(state)
        try:
            env = {"JELLYFIN_URL": jf_url, "JELLYFIN_API_KEY": jf_key}

            # 1) Default (opt-in OFF) + apply=True: zero POSTs!
            rep_default = bootstrap_stack.run_bootstrap(env, apply=True, profiles=set())
            self.assertTrue(rep_default["ok"])
            self.assertFalse(any(c[0] == "POST" for c in state.calls))
            self.assertEqual(rep_default["jellyfin_libraries"]["disabled_count"], 2)
            self.assertTrue(any(a["kind"] == "library_monitor" and a["status"] == "manual_step_required" for a in rep_default["actions"]))
            self.assertNotIn(jf_key, json.dumps(rep_default))

            # Verify German translation leaves no raw English note
            de_step = bootstrap_stack._localize_note(rep_default["next_steps"][0], "de")
            de_det = bootstrap_stack._localize_note(rep_default["actions"][0]["detail"], "de")
            self.assertIn("Mindestens eine Jellyfin-Film-/Serienbibliothek", de_step)
            self.assertIn("12h-Fallback", de_det)

            # 2) Opt-in ON + apply=False (dry-run): planned, zero POSTs
            rep_plan = bootstrap_stack.run_bootstrap(
                env, apply=False, profiles=set(), enable_jellyfin_realtime_monitor=True
            )
            self.assertFalse(any(c[0] == "POST" for c in state.calls))
            self.assertTrue(any(a["target"] == "Movies" and a["status"] == "planned" for a in rep_plan["actions"]))
            self.assertTrue(any(a["target"] == "NoId" and a["status"] == "error" for a in rep_plan["actions"]))

            # 3) Opt-in ON + apply=True: updates ONLY EnableRealtimeMonitor, preserves every other field verbatim
            state.libraries = [state.libraries[0]]  # isolate valid Movies lib for idempotent apply check
            rep_apply = bootstrap_stack.run_bootstrap(
                env, apply=True, profiles=set(), enable_jellyfin_realtime_monitor=True
            )
            self.assertTrue(rep_apply["ok"], rep_apply["errors"])
            posts = [c for c in state.calls if c[0] == "POST"]
            self.assertEqual(len(posts), 1)
            self.assertEqual(posts[0][1], "/Library/VirtualFolders/LibraryOptions")
            self.assertEqual(posts[0][2].get("Authorization"), f'MediaBrowser Token="{jf_key}"')
            sent_opts = posts[0][3]["LibraryOptions"]  # type: ignore[index]
            expected_opts = {**orig_opts, "EnableRealtimeMonitor": True}
            self.assertEqual(sent_opts, expected_opts)

            # 4) Second apply is idempotent (0 new POSTs, status=exists)
            rep_again = bootstrap_stack.run_bootstrap(
                env, apply=True, profiles=set(), enable_jellyfin_realtime_monitor=True
            )
            self.assertTrue(rep_again["ok"])
            self.assertEqual(sum(1 for c in state.calls if c[0] == "POST"), 1)
            self.assertTrue(any(a["target"] == "Movies" and a["status"] == "exists" for a in rep_again["actions"]))

            # 5) API error behavior: warning when opt-in OFF, fail-closed error when opt-in ON
            state.status_override = 401
            rep_warn = bootstrap_stack.run_bootstrap(env, apply=False, profiles=set())
            self.assertTrue(rep_warn["ok"])
            self.assertEqual(rep_warn["jellyfin_libraries"]["status"], "unavailable")
            self.assertTrue(rep_warn["warnings"])
            self.assertNotIn(jf_key, json.dumps(rep_warn))

            rep_fail = bootstrap_stack.run_bootstrap(
                env, apply=True, profiles=set(), enable_jellyfin_realtime_monitor=True
            )
            self.assertFalse(rep_fail["ok"])
            self.assertTrue(rep_fail["errors"])
            self.assertNotIn(jf_key, json.dumps(rep_fail))

            # 6) Client helper round-trip
            state.status_override = None
            jf_cli = JellyfinApiClient(jf_url, jf_key)
            vfs = jf_cli.virtual_folders()
            self.assertIsNotNone(vfs)
            self.assertEqual(len(vfs or []), 1)
            self.assertTrue(jf_cli.update_library_options("jf-mov-1", expected_opts))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
