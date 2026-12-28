"""P2-C regression & loopback HTTP integration tests: Seerr healing, Favorite sync, Access sync readback, cache pruning."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from toolkit.sync_access import run_access_sync_task  # noqa: E402
from toolkit.sync_clients import ArrApiClient, JellyfinApiClient, RequestClient  # noqa: E402
from toolkit.sync_media_ops import RetryCircuitBreaker  # noqa: E402
from toolkit.sync_tasks import run_favorite_sync_task, run_request_healing_task  # noqa: E402


class _LoopbackJsonServer:
    def __init__(self, handler_fn) -> None:
        self._fn = handler_fn
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                body = json.loads(raw.decode("utf-8")) if raw else None
                code, resp = outer._fn(method, self.path, body)
                if code == 204:
                    self.send_response(204)
                    self.end_headers()
                    return
                out = json.dumps(resp).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self) -> None:  # noqa: N802
                self._dispatch("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._dispatch("POST")

            def do_PUT(self) -> None:  # noqa: N802
                self._dispatch("PUT")

            def log_message(self, *_a) -> None:
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)


class P2CSeerrFavoriteAccessParityTests(unittest.TestCase):
    def test_request_healing_60s_cooldown_malformed_fields_and_http_retry(self) -> None:
        lock = threading.Lock()
        post_calls: list[str] = []
        retry_responses: list[tuple[int, dict]] = [(500, {"error": "down"}), (200, {"status": 2})]

        def _handle(method: str, path: str, _body):
            if method == "POST" and path == "/api/v1/request/42/retry":
                with lock:
                    post_calls.append(path)
                    return retry_responses.pop(0)
            return 404, {}

        srv = _LoopbackJsonServer(_handle)
        try:
            seerr = RequestClient(srv.url, "synth-seerr-key")
            breaker = RetryCircuitBreaker(max_retries=3, cooldown_sec=600.0)
            # Unrelated key still respects the global 600s cooldown.
            breaker.record_failure("backlog:radarr:1", now=1000.0)
            self.assertEqual(breaker.should_attempt("backlog:radarr:1", now=1070.0), (False, "cooldown"))

            reqs = [
                {"id": 42, "status": 4, "type": "movie", "createdAt": "2026-12-28T20:00:00Z"},
                {"id": 43, "status": "bad"},
                {"id": 44, "status": True},
                {"id": True, "status": 4},
                {"id": 0, "status": 4},
                {"id": -5, "status": 4},
                {"id": "", "status": 4},
            ]
            # Dry-run makes zero HTTP POST calls.
            r_dry = run_request_healing_task(seerr=seerr, requests=reqs, breaker=breaker, now=1000.0, apply_actions=False)
            self.assertTrue(r_dry["ok"])
            self.assertEqual([p["request_id"] for p in r_dry["proposals"]], [42])
            self.assertEqual(post_calls, [])

            # Attempt 1: HTTP 500 -> ok=False, error recorded, failure counted.
            r1 = run_request_healing_task(seerr=seerr, requests=reqs, breaker=breaker, now=1000.0, apply_actions=True)
            self.assertFalse(r1["ok"])
            self.assertEqual(r1["errors"], ["seerr:retry_failed:42"])
            self.assertEqual(r1["applied"], [])
            self.assertEqual(len(post_calls), 1)

            # At +50s (< 60s): still in cooldown.
            r_wait = run_request_healing_task(seerr=seerr, requests=reqs, breaker=breaker, now=1050.0, apply_actions=True)
            self.assertEqual(r_wait["applied"], [])
            self.assertEqual(len(post_calls), 1)

            # At +70s (>= 60s, overriding global 600s cooldown): retries and recovers!
            r2 = run_request_healing_task(seerr=seerr, requests=reqs, breaker=breaker, now=1070.0, apply_actions=True)
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["applied"], [{"service": "seerr", "request_id": 42, "action": "retry", "recovered": True}])
            self.assertNotIn("seerr_retry:42", breaker.export())
            self.assertEqual(len(post_calls), 2)
        finally:
            srv.close()

    def test_favorite_sync_write_errors_and_readback_real_http(self) -> None:
        state = {
            "movies": [
                {"id": 1, "title": "Alpha", "tmdbId": 101, "tags": []},
                {"id": 2, "title": "Beta", "tmdbId": 102, "tags": []},
            ],
            "tags": [],
            "tag_post_code": 201,
            "put_code": 200,
            "persist_put": True,
            "fail_readback_get": False,
            "movie_gets": 0,
            "tag_posts": 0,
            "puts": 0,
        }

        def _jf_handle(method: str, path: str, _body):
            if method == "GET" and path == "/Users":
                return 200, [{"Id": "u1", "Name": "alice", "Policy": {"IsDisabled": False}}]
            if method == "GET" and path.startswith("/Items"):
                return 200, {"Items": []}
            if method == "GET" and path.startswith("/Users/u1/Items"):
                return 200, {
                    "Items": [
                        {"Type": "Movie", "Name": "Alpha", "ProviderIds": {"Tmdb": "101"}},
                        {"Type": "Movie", "Name": "Beta", "ProviderIds": {"Tmdb": "102"}},
                    ]
                }
            return 404, {}

        def _arr_handle(method: str, path: str, body):
            if method == "GET" and path == "/api/v3/movie":
                state["movie_gets"] += 1
                if state["fail_readback_get"] and state["movie_gets"] >= 2:
                    return 500, {"error": "readback boom"}
                return 200, state["movies"]
            if method == "GET" and path == "/api/v3/tag":
                return 200, state["tags"]
            if method == "POST" and path == "/api/v3/tag":
                state["tag_posts"] += 1
                if state["tag_post_code"] >= 400:
                    return state["tag_post_code"], {"error": "tag boom"}
                tag = {"id": 7, "label": body["label"]}
                state["tags"].append(tag)
                return 201, tag
            if method == "PUT" and path.startswith("/api/v3/movie/"):
                state["puts"] += 1
                if state["put_code"] >= 400:
                    return state["put_code"], {"error": "put boom"}
                if state["persist_put"]:
                    mid = int(path.rsplit("/", 1)[1])
                    for mv in state["movies"]:
                        if mv["id"] == mid:
                            mv["tags"] = list(body["tags"])
                return 200, body
            return 404, {}

        jf_srv = _LoopbackJsonServer(_jf_handle)
        arr_srv = _LoopbackJsonServer(_arr_handle)
        try:
            jf = JellyfinApiClient(jf_srv.url, "synth-jf")
            rad = ArrApiClient(arr_srv.url, "synth-rad", service="radarr")
            son_off = ArrApiClient("", "", service="sonarr")

            # 1. Dry-run makes zero mutating calls.
            r_dry = run_favorite_sync_task(
                jellyfin=jf, radarr=rad, sonarr=son_off,
                excluded_usernames=frozenset(), favorite_tag="fav-keep",
                apply_actions=False, verify_readback=True,
            )
            self.assertTrue(r_dry["ok"])
            self.assertEqual((state["tag_posts"], state["puts"]), (0, 0))

            # 2. ensure_tag HTTP 500 -> ok=False, recorded once, does not hammer POST /api/v3/tag for movie #2.
            state["tag_post_code"] = 500
            r_tag_err = run_favorite_sync_task(
                jellyfin=jf, radarr=rad, sonarr=son_off,
                excluded_usernames=frozenset(), favorite_tag="fav-keep",
                apply_actions=True, verify_readback=True,
            )
            self.assertFalse(r_tag_err["ok"])
            self.assertEqual(r_tag_err["errors"], ["radarr:ensure_tag_failed"])
            self.assertEqual(r_tag_err["applied"], [])
            self.assertEqual(state["tag_posts"], 1)

            # 3. PUT HTTP 500 -> ok=False, update_failed recorded per item.
            state["tag_post_code"] = 201
            state["tags"] = [{"id": 7, "label": "fav-keep"}]
            state["put_code"] = 500
            r_put_err = run_favorite_sync_task(
                jellyfin=jf, radarr=rad, sonarr=son_off,
                excluded_usernames=frozenset(), favorite_tag="fav-keep",
                apply_actions=True, verify_readback=True,
            )
            self.assertFalse(r_put_err["ok"])
            self.assertEqual(r_put_err["errors"], ["radarr:update_failed:1", "radarr:update_failed:2"])
            self.assertEqual(r_put_err["applied"], [])

            # 4. PUT HTTP 200 silently ignored -> readback_mismatch detected!
            state["put_code"] = 200
            state["persist_put"] = False
            r_rb_mm = run_favorite_sync_task(
                jellyfin=jf, radarr=rad, sonarr=son_off,
                excluded_usernames=frozenset(), favorite_tag="fav-keep",
                apply_actions=True, verify_readback=True,
            )
            self.assertFalse(r_rb_mm["ok"])
            self.assertEqual(r_rb_mm["errors"], ["radarr:readback_mismatch:1", "radarr:readback_mismatch:2"])
            self.assertEqual(r_rb_mm["applied"], [])

            # 5. Readback GET HTTP 500 -> readback_unavailable, applied stays empty!
            state["persist_put"] = True
            state["fail_readback_get"] = True
            state["movie_gets"] = 0
            r_rb_down = run_favorite_sync_task(
                jellyfin=jf, radarr=rad, sonarr=son_off,
                excluded_usernames=frozenset(), favorite_tag="fav-keep",
                apply_actions=True, verify_readback=True,
            )
            self.assertFalse(r_rb_down["ok"])
            self.assertEqual(r_rb_down["errors"], ["radarr:readback_unavailable"])
            self.assertEqual(r_rb_down["applied"], [])

            # 6. Positive confirmed write + readback -> ok=True, applied=[1, 2].
            state["fail_readback_get"] = False
            state["movies"] = [
                {"id": 1, "title": "Alpha", "tmdbId": 101, "tags": []},
                {"id": 2, "title": "Beta", "tmdbId": 102, "tags": []},
            ]
            r_ok = run_favorite_sync_task(
                jellyfin=jf, radarr=rad, sonarr=son_off,
                excluded_usernames=frozenset(), favorite_tag="fav-keep",
                apply_actions=True, verify_readback=True,
            )
            self.assertTrue(r_ok["ok"])
            self.assertEqual(r_ok["errors"], [])
            self.assertEqual(len(r_ok["applied"]), 2)
        finally:
            jf_srv.close()
            arr_srv.close()

    def test_access_sync_readback_mismatch_failure_and_items_none_real_http(self) -> None:
        state = {
            "users": [
                {
                    "Id": "u-a",
                    "Name": "alice",
                    "Policy": {"EnableAllFolders": True, "EnabledFolders": [], "IsAdministrator": False},
                },
                {
                    "Id": "u-b",
                    "Name": "bob",
                    "Policy": {"EnableAllFolders": True, "EnabledFolders": [], "IsAdministrator": False},
                },
            ],
            "ignore_post_for": set(),
            "fail_readback_for": set(),
            "posts": 0,
            "user_gets": {},
        }

        def _jf_handle(method: str, path: str, body):
            if method == "GET" and path == "/System/Info":
                return 200, {"Id": "srv-p2c"}
            if method == "GET" and path == "/Users":
                return 200, state["users"]
            if method == "GET" and path == "/Library/MediaFolders":
                return 200, {"Items": [{"Id": "f1", "Name": "Movies"}]}
            if method == "GET" and path.startswith("/Users/") and path.count("/") == 2:
                uid = path.split("/")[2]
                state["user_gets"][uid] = state["user_gets"].get(uid, 0) + 1
                if uid in state["fail_readback_for"] and state["user_gets"][uid] >= 2:
                    return 500, {"error": "rb fail"}
                for u in state["users"]:
                    if u["Id"] == uid:
                        return 200, u
                return 404, {}
            if method == "POST" and path.startswith("/Users/") and path.endswith("/Policy"):
                uid = path.split("/")[2]
                state["posts"] += 1
                if uid not in state["ignore_post_for"]:
                    for u in state["users"]:
                        if u["Id"] == uid:
                            u["Policy"] = body
                return 204, None
            return 404, {}

        srv = _LoopbackJsonServer(_jf_handle)
        try:
            jf = JellyfinApiClient(srv.url, "synth-jf")
            with tempfile.TemporaryDirectory() as td:
                map_path = Path(td) / "map.json"
                map_path.write_text(
                    json.dumps(
                        {
                            "users": [
                                {"jellyfin_user": "alice", "allow_folders": ["Movies"]},
                                {"jellyfin_user": "bob", "allow_folders": ["Movies"]},
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                # Preview to obtain exact plan_sha256 (items() outage irrelevant because access sync never calls it).
                prev = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash="",
                    excluded_usernames=frozenset(),
                    max_changes=5,
                    apply_actions=False,
                )
                self.assertEqual(state["posts"], 0)
                plan_hash = prev["plan_sha256"]

                # Partial failure: alice persisted & verified, bob HTTP 204 silently ignored -> mismatch!
                state["ignore_post_for"] = {"u-b"}
                res_mm = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash=plan_hash,
                    excluded_usernames=frozenset(),
                    max_changes=5,
                    apply_actions=True,
                )
                self.assertFalse(res_mm["ok"])
                self.assertTrue(res_mm["partial_failure"])
                self.assertEqual([a["user"] for a in res_mm["applied"]], ["alice"])
                self.assertEqual(res_mm["errors"], ["policy_readback_mismatch:bob"])

                # Readback GET HTTP 500 for bob -> policy_readback_failed, bob NOT in applied.
                state["ignore_post_for"] = set()
                state["fail_readback_for"] = {"u-b"}
                state["user_gets"] = {}
                prev_b = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash="",
                    excluded_usernames=frozenset(),
                    max_changes=5,
                    apply_actions=False,
                )
                res_rbf = run_access_sync_task(
                    jellyfin=jf,
                    access_map_file=str(map_path),
                    confirm_hash=prev_b["plan_sha256"],
                    excluded_usernames=frozenset(),
                    max_changes=5,
                    apply_actions=True,
                )
                self.assertFalse(res_rbf["ok"])
                self.assertEqual(res_rbf["applied"], [])
                self.assertEqual(res_rbf["errors"], ["policy_readback_failed:bob"])
        finally:
            srv.close()

    def test_jellyfin_refresh_prunes_and_seerr_caches_empty(self) -> None:
        # Maps to Ref test_overhaul.py::test_jellyfin_refresh_prunes_and_seerr_caches_empty
        get_count = {"seerr": 0, "jf_post": 0}

        def _handle(method: str, path: str, _body):
            if method == "GET" and path.startswith("/api/v1/request"):
                get_count["seerr"] += 1
                return 200, {"results": [], "pageInfo": {"results": 0}}
            if method == "POST" and "/Items/fresh/Refresh" in path:
                get_count["jf_post"] += 1
                return 204, None
            return 404, {}

        srv = _LoopbackJsonServer(_handle)
        try:
            seerr = RequestClient(srv.url, "synth-seerr")
            self.assertEqual(seerr.all_requests_cached(), [])
            self.assertEqual(seerr.all_requests_cached(), [])
            self.assertEqual(get_count["seerr"], 1)

            jf = JellyfinApiClient(srv.url, "synth-jf")
            jf._last_item_refresh["stale"] = time.monotonic() - 500.0
            self.assertTrue(jf.trigger_refresh("fresh"))
            self.assertNotIn("stale", jf._last_item_refresh)
            self.assertIn("fresh", jf._last_item_refresh)
            self.assertEqual(get_count["jf_post"], 1)
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
