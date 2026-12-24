"""Positive & negative HTTP-contract tests for explicit Jellyfin access sync.

Uses an in-process local loopback mock Jellyfin server (not a real upstream instance).
"""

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

from toolkit.sync_access import (  # noqa: E402
    build_access_rollback_plan,
    run_access_sync_task,
    validate_access_map,
)
from toolkit.sync_clients import JellyfinApiClient  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402


class _MockJellyfinState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.server_id = "srv-mock-001"
        self.hide_sys_info = False
        self.users = [
            {
                "Id": "u-alice",
                "Name": "alice",
                "Policy": {
                    "EnableAllFolders": True,
                    "EnabledFolders": [],
                    "IsAdministrator": False,
                    "EnableContentDownloading": True,
                    "EnableRemoteAccess": True,
                    "MaxParentalRating": None,
                },
            },
            {
                "Id": "u-bob",
                "Name": "bob",
                "Policy": {
                    "EnableAllFolders": True,
                    "EnabledFolders": [],
                    "IsAdministrator": False,
                    "EnableContentDownloading": False,
                    "EnableRemoteAccess": True,
                    "MaxParentalRating": None,
                },
            },
            {
                "Id": "u-svc",
                "Name": "automation-svc",
                "Policy": {
                    "EnableAllFolders": True,
                    "EnabledFolders": [],
                    "IsAdministrator": True,
                },
            },
        ]
        self.folders = [
            {"Id": "f-movies", "Name": "Movies"},
            {"Id": "f-shows", "Name": "Shows"},
            {"Id": "f-private", "Name": "HomeVideos"},
        ]
        self.policy_posts: list[tuple[str, dict]] = []
        self.fail_user_id: str | None = None
        self.hide_folders = False
        self.drift_on_refetch: dict[str, dict] = {}


def _start_mock_jf(state: _MockJellyfinState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send(self, code: int, body: object) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            with state.lock:
                if self.path == "/System/Info":
                    if state.hide_sys_info:
                        self._send(500, {"error": "unavailable"})
                        return
                    self._send(200, {"Id": state.server_id})
                    return
                if self.path == "/Users":
                    self._send(200, state.users)
                    return
                if self.path.startswith("/Users/") and self.path.count("/") == 2:
                    uid = self.path.split("/")[2]
                    if uid in state.drift_on_refetch:
                        self._send(200, state.drift_on_refetch[uid])
                        return
                    for u in state.users:
                        if u["Id"] == uid:
                            self._send(200, u)
                            return
                    self._send(404, {})
                    return
                if self.path == "/Library/MediaFolders":
                    if state.hide_folders:
                        self._send(500, {"error": "boom"})
                        return
                    self._send(200, {"Items": state.folders})
                    return
            self._send(404, {})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path.startswith("/Users/") and self.path.endswith("/Policy"):
                uid = self.path.split("/")[2]
                with state.lock:
                    state.policy_posts.append((uid, body))
                    if state.fail_user_id == uid:
                        self._send(500, {"error": "forced"})
                        return
                    for u in state.users:
                        if u["Id"] == uid:
                            u["Policy"] = body
                            break
                self.send_response(204)
                self.end_headers()
                return
            self._send(404, {})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


class TestAccessSync(unittest.TestCase):
    def test_defaults_disabled(self) -> None:
        s = SyncSettings()
        self.assertFalse(s.enable_access_sync)
        self.assertEqual(s.access_map_file, "")
        self.assertEqual(s.access_confirm_hash, "")
        self.assertEqual(s.access_max_changes, 5)

    def test_schema_rejects_wildcards_duplicates_and_global_grants(self) -> None:
        bad_cases = [
            {},
            {"users": [{"jellyfin_user": "*", "allow_folders": ["Movies"]}]},
            {"users": [{"jellyfin_user": "all", "allow_folders": ["Movies"]}]},
            {"users": [{"jellyfin_user": "alice", "allow_folders": ["*"]}]},
            {"users": [{"jellyfin_user": "alice"}, {"jellyfin_user": "ALICE"}]},
            {"users": [{"jellyfin_user": "alice", "enable_all_folders": True}]},
            {"users": [{"jellyfin_user": "alice", "is_administrator": True}]},
            {"users": [{"jellyfin_user": "alice", "max_parental_rating": 200}]},
        ]
        for case in bad_cases:
            ok, _err = validate_access_map(case)
            self.assertFalse(ok, f"Expected rejection for {case}")

        good = {
            "users": [
                {"jellyfin_user": "alice", "allow_folders": ["Movies", "Shows"], "enable_all_folders": False, "is_administrator": False, "allow_downloads": False}
            ]
        }
        self.assertEqual(validate_access_map(good), (True, ""))

    def test_plan_hash_binding_drift_snapshot_order_expiry_and_idempotency(self) -> None:
        state = _MockJellyfinState()
        srv, url = _start_mock_jf(state)
        try:
            jf = JellyfinApiClient(url, "disposable-token")
            with tempfile.TemporaryDirectory() as td:
                map_path = Path(td) / "access-map.json"
                access_map = {
                    "users": [
                        {
                            "jellyfin_user": "alice",
                            "allow_folders": ["Movies", "Shows"],
                            "enable_all_folders": False,
                            "is_administrator": False,
                            "allow_downloads": False,
                        }
                    ]
                }
                map_path.write_text(json.dumps(access_map), encoding="utf-8")
                snapshots: list[dict] = []
                plan_seen: dict[str, float] = {}
                events: list[str] = []

                # 1. Dry-run preview returns concrete plan_sha256 bound to server_id + user + policies
                r_dry = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash="",
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=False,
                    snapshots=snapshots,
                    plan_seen=plan_seen,
                    now=1000.0,
                )
                self.assertTrue(r_dry["ok"])
                self.assertFalse(r_dry["blocked"])
                self.assertEqual(r_dry["server_id"], "srv-mock-001")
                self.assertNotEqual(r_dry["plan_sha256"], r_dry["map_sha256"])
                self.assertEqual(r_dry["unmapped_users"], ["bob"])
                self.assertEqual(r_dry["skipped_service_users"], ["automation-svc"])
                self.assertEqual(state.policy_posts, [])

                # 2. Static map_sha256 MUST NOT satisfy confirm_hash (regression!)
                r_map_only = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash=r_dry["map_sha256"],
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=True,
                    plan_seen=plan_seen,
                    now=1001.0,
                )
                self.assertTrue(r_map_only["blocked"])
                self.assertEqual(r_map_only["reason"], "confirm_hash_mismatch")

                # 3. Server ID change invalidates old plan_sha256
                state.server_id = "srv-other-999"
                r_srv = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash=r_dry["plan_sha256"],
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=True,
                    plan_seen=plan_seen,
                    now=1002.0,
                )
                self.assertTrue(r_srv["blocked"])
                self.assertEqual(r_srv["reason"], "confirm_hash_mismatch")
                state.server_id = "srv-mock-001"

                # 4. Expired plan rejected
                r_exp = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash=r_dry["plan_sha256"],
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=True,
                    plan_seen=plan_seen,
                    plan_max_age_sec=60.0,
                    now=1100.0,
                )
                self.assertTrue(r_exp["blocked"])
                self.assertEqual(r_exp["reason"], "plan_expired")

                # 5. Concurrent policy drift between plan read and write blocks mutation
                state.drift_on_refetch["u-alice"] = {
                    "Id": "u-alice",
                    "Name": "alice",
                    "Policy": {"EnableAllFolders": False, "EnabledFolders": ["f-private"]},
                }
                r_drift = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash=r_dry["plan_sha256"],
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=True,
                    plan_seen=plan_seen,
                    now=1005.0,
                )
                self.assertFalse(r_drift["ok"])
                self.assertTrue(any("policy_drifted_before_write" in e for e in r_drift["errors"]))
                self.assertEqual(state.policy_posts, [])
                state.drift_on_refetch.clear()

                # 6. Snapshot persistence failure aborts BEFORE calling POST /Policy
                r_snapfail = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash=r_dry["plan_sha256"],
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=True,
                    snapshots=snapshots,
                    persist_snapshot_fn=lambda _s: False,
                    plan_seen=plan_seen,
                    now=1006.0,
                )
                self.assertTrue(r_snapfail["blocked"])
                self.assertEqual(state.policy_posts, [])
                self.assertEqual(snapshots, [])

                # 7. Valid apply persists snapshot BEFORE POST, updates alice, leaves bob untouched
                def _persist(snaps):
                    self.assertEqual(len(snaps), 1)
                    self.assertEqual(state.policy_posts, [])
                    events.append("snapshot_persisted")
                    return True

                r_app = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash=r_dry["plan_sha256"],
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=True,
                    snapshots=snapshots,
                    persist_snapshot_fn=_persist,
                    plan_seen=plan_seen,
                    now=1007.0,
                )
                self.assertTrue(r_app["ok"])
                self.assertEqual(events, ["snapshot_persisted"])
                self.assertEqual(state.users[0]["Policy"]["EnabledFolders"], ["f-movies", "f-shows"])
                self.assertTrue(state.users[1]["Policy"]["EnableAllFolders"])

                rb = build_access_rollback_plan(snapshots[0])
                self.assertTrue(rb["ok"] and rb["dry_run"])
                self.assertEqual(rb["endpoint"], "/Users/u-alice/Policy")

                # 8. Second run is idempotent (0 POSTs)
                r_idem = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash=r_dry["plan_sha256"],
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=True,
                    plan_seen=plan_seen,
                    now=1008.0,
                )
                self.assertEqual(r_idem["proposals"], [])
                self.assertEqual(r_idem["unchanged"], ["alice"])
                self.assertEqual(len(state.policy_posts), 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_ambiguous_server_users_admin_guard_cap_and_partial_failure(self) -> None:
        state = _MockJellyfinState()
        srv, url = _start_mock_jf(state)
        try:
            jf = JellyfinApiClient(url, "disposable-token")
            with tempfile.TemporaryDirectory() as td:
                # Missing /System/Info fails closed
                state.hide_sys_info = True
                mp = Path(td) / "two.json"
                two_map = {
                    "users": [
                        {"jellyfin_user": "alice", "allow_folders": ["Movies"]},
                        {"jellyfin_user": "bob", "allow_folders": ["Movies"]},
                    ]
                }
                mp.write_text(json.dumps(two_map), encoding="utf-8")
                r_nosys = run_access_sync_task(
                    jellyfin=jf, access_map_file=str(mp), confirm_hash="", excluded_usernames=frozenset(), max_changes=5, apply_actions=False
                )
                self.assertTrue(r_nosys["blocked"])
                self.assertEqual(r_nosys["reason"], "jellyfin_server_id_unavailable")
                state.hide_sys_info = False

                # Duplicate username on server fails closed
                state.users.append({"Id": "u-alice-dup", "Name": "ALICE", "Policy": {}})
                r_dup = run_access_sync_task(
                    jellyfin=jf, access_map_file=str(mp), confirm_hash="", excluded_usernames=frozenset(), max_changes=5, apply_actions=False
                )
                self.assertTrue(r_dup["blocked"])
                self.assertIn("ambiguous_server_username", r_dup["reason"])
                state.users.pop()

                # Modifying existing admin without allow_global_grant fails closed
                adm_path = Path(td) / "adm.json"
                adm_path.write_text(json.dumps({"users": [{"jellyfin_user": "automation-svc", "allow_folders": ["Movies"]}]}), encoding="utf-8")
                r_adm = run_access_sync_task(
                    jellyfin=jf, access_map_file=str(adm_path), confirm_hash="", excluded_usernames=frozenset(), max_changes=5, apply_actions=False
                )
                self.assertTrue(r_adm["blocked"])
                self.assertIn("cannot_modify_admin_account", r_adm["reason"])

                # Unknown folder fails closed
                unk_path = Path(td) / "unk.json"
                unk_path.write_text(json.dumps({"users": [{"jellyfin_user": "alice", "allow_folders": ["DoesNotExist"]}]}), encoding="utf-8")
                r_unk = run_access_sync_task(
                    jellyfin=jf, access_map_file=str(unk_path), confirm_hash="", excluded_usernames=frozenset(), max_changes=5, apply_actions=False
                )
                self.assertTrue(r_unk["blocked"])
                self.assertIn("unknown_folder", r_unk["reason"])

                # Symlink map rejected
                link_path = Path(td) / "link.json"
                link_path.symlink_to(unk_path)
                r_sym = run_access_sync_task(
                    jellyfin=jf, access_map_file=str(link_path), confirm_hash="", excluded_usernames=frozenset(), max_changes=5, apply_actions=False
                )
                self.assertTrue(r_sym["blocked"])
                self.assertEqual(r_sym["reason"], "access_map_file_missing_or_symlink")

                # max_changes cap blocks oversized batch
                r_cap = run_access_sync_task(
                    jellyfin=jf, access_map_file=str(mp), confirm_hash="", excluded_usernames=frozenset(), max_changes=1, apply_actions=False
                )
                self.assertTrue(r_cap["blocked"])
                self.assertIn("max_changes_exceeded", r_cap["reason"])

                # HTTP 500 on one user isolated cleanly and marked partial_failure=True, ok=False
                r_plan = run_access_sync_task(
                    jellyfin=jf, access_map_file=str(mp), confirm_hash="", excluded_usernames=frozenset(), max_changes=5, apply_actions=False
                )
                state.fail_user_id = "u-alice"
                r_part = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(mp),
                    confirm_hash=r_plan["plan_sha256"],
                    excluded_usernames=frozenset(),
                    max_changes=5,
                    apply_actions=True,
                )
                self.assertFalse(r_part["ok"])
                self.assertTrue(r_part["partial_failure"])
                self.assertEqual(len(r_part["errors"]), 1)
                self.assertEqual([a["user"] for a in r_part["applied"]], ["bob"])

                # Unavailable folders API fails closed
                state.hide_folders = True
                r_api = run_access_sync_task(
                    jellyfin=jf, access_map_file=str(mp), confirm_hash="", excluded_usernames=frozenset(), max_changes=5, apply_actions=False
                )
                self.assertTrue(r_api["blocked"])
                self.assertEqual(r_api["reason"], "jellyfin_users_or_folders_unavailable")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
