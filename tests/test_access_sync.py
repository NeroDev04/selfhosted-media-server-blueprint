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

from toolkit.sync_access import canonical_map_sha256, run_access_sync_task, validate_access_map  # noqa: E402
from toolkit.sync_clients import JellyfinApiClient  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402


class _MockJellyfinState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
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
            if self.path == "/Users":
                with state.lock:
                    self._send(200, state.users)
                return
            if self.path == "/Library/MediaFolders":
                with state.lock:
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

    def test_dry_run_hash_gate_apply_snapshot_and_idempotency(self) -> None:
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
                expected_hash = canonical_map_sha256(access_map)
                snapshots: list[dict] = []

                # 1. Dry-run preview -> 0 POSTs, unmapped bob & service user untouched
                r_dry = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash="",
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=False,
                    snapshots=snapshots,
                    now=1000.0,
                )
                self.assertFalse(r_dry["blocked"])
                self.assertEqual(r_dry["map_sha256"], expected_hash)
                self.assertEqual(len(r_dry["proposals"]), 1)
                self.assertEqual(r_dry["unmapped_users"], ["bob"])
                self.assertEqual(r_dry["skipped_service_users"], ["automation-svc"])
                self.assertEqual(state.policy_posts, [])

                # 2. Wrong confirm hash -> blocked, 0 POSTs
                r_bad_hash = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash="deadbeef",
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=True,
                    snapshots=snapshots,
                    now=1001.0,
                )
                self.assertTrue(r_bad_hash["blocked"])
                self.assertEqual(r_bad_hash["reason"], "confirm_hash_mismatch")
                self.assertEqual(state.policy_posts, [])

                # 3. Valid apply -> updates alice, saves rollback snapshot
                r_app = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash=expected_hash,
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=True,
                    snapshots=snapshots,
                    now=1002.0,
                )
                self.assertFalse(r_app["blocked"])
                self.assertEqual(len(r_app["applied"]), 1)
                self.assertEqual(len(snapshots), 1)
                self.assertTrue(snapshots[0]["previous_policy"]["EnableAllFolders"])
                self.assertEqual(state.users[0]["Policy"]["EnabledFolders"], ["f-movies", "f-shows"])
                self.assertFalse(state.users[0]["Policy"]["EnableAllFolders"])
                self.assertTrue(state.users[1]["Policy"]["EnableAllFolders"])  # bob untouched!

                # 4. Second apply -> idempotent no-op
                r_idem = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash=expected_hash,
                    excluded_usernames=frozenset({"automation-svc"}),
                    max_changes=5,
                    apply_actions=True,
                    snapshots=snapshots,
                    now=1003.0,
                )
                self.assertEqual(r_idem["proposals"], [])
                self.assertEqual(r_idem["unchanged"], ["alice"])
                self.assertEqual(len(state.policy_posts), 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_unknown_folder_missing_api_cap_symlink_and_partial_failure(self) -> None:
        state = _MockJellyfinState()
        srv, url = _start_mock_jf(state)
        try:
            jf = JellyfinApiClient(url, "disposable-token")
            with tempfile.TemporaryDirectory() as td:
                # Unknown folder fails closed
                unk_path = Path(td) / "unk.json"
                unk_map = {"users": [{"jellyfin_user": "alice", "allow_folders": ["DoesNotExist"]}]}
                unk_path.write_text(json.dumps(unk_map), encoding="utf-8")
                r_unk = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(unk_path),
                    confirm_hash=canonical_map_sha256(unk_map),
                    excluded_usernames=frozenset(),
                    max_changes=5,
                    apply_actions=True,
                )
                self.assertTrue(r_unk["blocked"])
                self.assertIn("unknown_folder", r_unk["reason"])

                # Symlink map rejected
                link_path = Path(td) / "link.json"
                link_path.symlink_to(unk_path)
                r_sym = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(link_path),
                    confirm_hash="",
                    excluded_usernames=frozenset(),
                    max_changes=5,
                    apply_actions=False,
                )
                self.assertTrue(r_sym["blocked"])
                self.assertEqual(r_sym["reason"], "access_map_file_missing_or_symlink")

                # max_changes cap blocks oversized batch
                two_path = Path(td) / "two.json"
                two_map = {
                    "users": [
                        {"jellyfin_user": "alice", "allow_folders": ["Movies"]},
                        {"jellyfin_user": "bob", "allow_folders": ["Movies"]},
                    ]
                }
                two_path.write_text(json.dumps(two_map), encoding="utf-8")
                r_cap = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(two_path),
                    confirm_hash=canonical_map_sha256(two_map),
                    excluded_usernames=frozenset(),
                    max_changes=1,
                    apply_actions=True,
                )
                self.assertTrue(r_cap["blocked"])
                self.assertIn("max_changes_exceeded", r_cap["reason"])
                self.assertEqual(state.policy_posts, [])

                # HTTP 500 on one user isolated cleanly
                state.fail_user_id = "u-alice"
                r_part = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(two_path),
                    confirm_hash=canonical_map_sha256(two_map),
                    excluded_usernames=frozenset(),
                    max_changes=5,
                    apply_actions=True,
                )
                self.assertEqual(len(r_part["errors"]), 1)
                self.assertIn("alice", r_part["errors"][0])
                self.assertEqual(len(r_part["applied"]), 1)
                self.assertEqual(r_part["applied"][0]["user"], "bob")

                # Unavailable folders API fails closed
                state.hide_folders = True
                r_api = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(two_path),
                    confirm_hash="",
                    excluded_usernames=frozenset(),
                    max_changes=5,
                    apply_actions=False,
                )
                self.assertTrue(r_api["blocked"])
                self.assertEqual(r_api["reason"], "jellyfin_users_or_folders_unavailable")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
