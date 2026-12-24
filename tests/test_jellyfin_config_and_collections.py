"""Positive & negative HTTP-contract tests for jellyfin_config.py and sync_collections.py."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import jellyfin_config as jc  # noqa: E402
from toolkit.sync_clients import JellyfinApiClient  # noqa: E402
from toolkit.sync_collections import run_collection_sync_task, validate_collection_policy  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402


class _MockJfState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.server_id = "srv-cfg-1"
        self.branding = {"LoginDisclaimer": "Old", "CustomCss": "", "SplashscreenEnabled": False}
        self.system = {"ServerName": "OldName", "UICulture": "en-US"}
        self.items = [
            {"Id": "bs-old", "Name": "Legacy Group", "Type": "BoxSet"},
            {"Id": "bs-keep", "Name": "Favorites", "Type": "BoxSet"},
            {"Id": "mv-1", "Name": "Legacy Group", "Type": "Movie"},  # MUST NEVER be deleted!
        ]
        self.branding_posts = 0
        self.system_posts = 0
        self.deleted_ids: list[str] = []


def _start_mock_jf(state: _MockJfState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send(self, code: int, obj: object) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            with state.lock:
                if self.path == "/System/Info":
                    self._send(200, {"Id": state.server_id})
                    return
                if self.path == "/Branding/Configuration":
                    self._send(200, state.branding)
                    return
                if self.path == "/System/Configuration":
                    self._send(200, state.system)
                    return
                if self.path.startswith("/Items?"):
                    items = [x for x in state.items if "BoxSet" not in self.path or x.get("Type") == "BoxSet"]
                    self._send(200, {"Items": items})
                    return
            self._send(404, {})

        def do_POST(self) -> None:  # noqa: N802
            ln = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln else {}
            with state.lock:
                if self.path == "/System/Configuration/Branding":
                    state.branding = body
                    state.branding_posts += 1
                    self.send_response(204)
                    self.end_headers()
                    return
                if self.path == "/System/Configuration":
                    state.system = body
                    state.system_posts += 1
                    self.send_response(204)
                    self.end_headers()
                    return
            self._send(404, {})

        def do_DELETE(self) -> None:  # noqa: N802
            if self.path.startswith("/Items/"):
                iid = self.path.split("/")[2]
                with state.lock:
                    state.deleted_ids.append(iid)
                    state.items = [x for x in state.items if x["Id"] != iid]
                self.send_response(204)
                self.end_headers()
                return
            self._send(404, {})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class TestJellyfinConfigAndCollections(unittest.TestCase):
    def test_css_validation_and_defaults(self) -> None:
        s = SyncSettings()
        self.assertFalse(s.enable_collection_sync)
        self.assertFalse(s.enable_orphan_import)
        self.assertFalse(s.retention_season_level)
        self.assertEqual(jc.validate_custom_css(":root { --a: #fff; }"), (True, ""))
        self.assertFalse(jc.validate_custom_css("body { background: url(javascript:alert(1)); }")[0])
        self.assertFalse(jc.validate_custom_css("@import url('https://evil.example/x.css');")[0])
        self.assertFalse(jc.validate_custom_css("a" * (jc.MAX_CSS_BYTES + 1))[0])

    def test_jellyfin_config_preview_hash_snapshot_apply_idempotency_and_rollback(self) -> None:
        state = _MockJfState()
        srv, url = _start_mock_jf(state)
        try:
            jf = JellyfinApiClient(url, "disp-tok")
            with tempfile.TemporaryDirectory() as td:
                snap = Path(td) / "snap.json"
                bad_prof = {"branding": {"BadKey": "x"}}
                r_bad = jc.plan_jellyfin_config(client=jf, profile=bad_prof, apply_actions=False)
                self.assertTrue(r_bad["blocked"])

                prof = {
                    "branding": {"LoginDisclaimer": "Authorized only", "CustomCss": ":root { --x: 1; }"},
                    "system": {"ServerName": "Example Server"},
                }
                r_prev = jc.plan_jellyfin_config(client=jf, profile=prof, apply_actions=False)
                self.assertTrue(r_prev["ok"] and r_prev["plan_sha256"])
                self.assertEqual(state.branding_posts, 0)

                # Wrong hash blocked
                r_mis = jc.plan_jellyfin_config(
                    client=jf, profile=prof, snapshot_file=snap, confirm_hash="bad", apply_actions=True
                )
                self.assertTrue(r_mis["blocked"])
                self.assertFalse(snap.exists())

                # Valid apply saves 0600 snapshot BEFORE posting
                r_app = jc.plan_jellyfin_config(
                    client=jf, profile=prof, snapshot_file=snap, confirm_hash=r_prev["plan_sha256"], apply_actions=True
                )
                self.assertTrue(r_app["ok"])
                self.assertEqual(set(r_app["applied"]), {"branding", "system"})
                self.assertTrue(snap.is_file())
                self.assertEqual(oct(snap.stat().st_mode & 0o777), "0o600")
                self.assertEqual(jc.rollback_preview(snap)["has_branding_backup"], True)

                # Idempotent second run -> 0 posts
                r_idem = jc.plan_jellyfin_config(client=jf, profile=prof, apply_actions=False)
                self.assertEqual(r_idem["branding_diff"], {})
                self.assertEqual(r_idem["system_diff"], {})
                self.assertEqual(state.branding_posts, 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_collection_sync_safety_and_boxset_only(self) -> None:
        self.assertFalse(validate_collection_policy({"deny_names": ["*"]})[0])
        state = _MockJfState()
        srv, url = _start_mock_jf(state)
        try:
            jf = JellyfinApiClient(url, "disp-tok")
            with tempfile.TemporaryDirectory() as td:
                pol_path = Path(td) / "collections.json"
                pol_path.write_text(
                    json.dumps({"allow_names": ["Favorites"], "deny_names": ["Legacy Group", "Favorites"], "deny_ids": []}),
                    encoding="utf-8",
                )
                snaps: list[dict] = []
                r_prev = run_collection_sync_task(
                    jellyfin=jf, policy_file=str(pol_path), confirm_hash="", max_changes=5, apply_actions=False
                )
                self.assertTrue(r_prev["ok"])
                # Only bs-old targeted; Favorites protected by allow_names; Movie mv-1 untouched!
                self.assertEqual([p["id"] for p in r_prev["proposals"]], ["bs-old"])
                self.assertEqual(state.deleted_ids, [])

                # Hash mismatch & snapshot persist fail block DELETE
                self.assertTrue(
                    run_collection_sync_task(
                        jellyfin=jf, policy_file=str(pol_path), confirm_hash="wrong", apply_actions=True
                    )["blocked"]
                )
                self.assertTrue(
                    run_collection_sync_task(
                        jellyfin=jf, policy_file=str(pol_path), confirm_hash=r_prev["plan_sha256"],
                        apply_actions=True, snapshots=snaps, persist_snapshot_fn=lambda _s: False,
                    )["blocked"]
                )
                self.assertEqual(state.deleted_ids, [])

                # Renamed-BoxSet drift right before DELETE must abort fail-closed
                orig_items = jf.items
                calls = [0]

                def _drifted_items(item_types: str = "BoxSet"):
                    calls[0] += 1
                    data = orig_items(item_types=item_types)
                    if calls[0] >= 2 and isinstance(data, list):
                        return [{**x, "Name": "Favorites"} if x.get("Id") == "bs-old" else x for x in data]
                    return data

                jf.items = _drifted_items  # type: ignore[method-assign]
                r_drift = run_collection_sync_task(
                    jellyfin=jf, policy_file=str(pol_path), confirm_hash=r_prev["plan_sha256"],
                    apply_actions=True, snapshots=snaps, persist_snapshot_fn=lambda _s: True, now=499.0,
                )
                self.assertFalse(r_drift["ok"])
                self.assertTrue(any("boxset_missing_or_drifted" in e for e in r_drift["errors"]))
                self.assertEqual(state.deleted_ids, [])
                jf.items = orig_items  # type: ignore[method-assign]

                r_app = run_collection_sync_task(
                    jellyfin=jf, policy_file=str(pol_path), confirm_hash=r_prev["plan_sha256"],
                    apply_actions=True, snapshots=snaps, persist_snapshot_fn=lambda _s: True, now=500.0,
                )
                self.assertTrue(r_app["ok"])
                self.assertEqual(state.deleted_ids, ["bs-old"])
                self.assertEqual(len(snaps), 1)
                self.assertTrue(any(x["Id"] == "mv-1" for x in state.items))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
