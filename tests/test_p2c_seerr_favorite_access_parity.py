"""P2-C regression & loopback HTTP integration tests: Seerr healing, Favorite sync, Access sync readback, cache pruning."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import gc
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import warnings

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from toolkit.http_client import HttpClient, ServiceHealth  # noqa: E402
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

    def test_arr_tag_strict_ids_radarr_and_sonarr_real_http(self) -> None:
        raw_state: dict[str, object] = {
            "get_tags_raw": b"[]",
            "post_tag_raw": b'{"id": 9, "label": "keep-fav"}',
            "post_tag_code": 201,
            "tag_posts": 0,
            "puts": 0,
            "items": [],
        }

        class _RawHandler(BaseHTTPRequestHandler):
            def _write_bytes(self, code: int, payload: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/Users":
                    self._write_bytes(
                        200,
                        json.dumps([{"Id": "u1", "Name": "alice", "Policy": {"IsDisabled": False}}]).encode("utf-8"),
                    )
                elif self.path.startswith("/Items"):
                    self._write_bytes(200, b'{"Items": []}')
                elif self.path.startswith("/Users/u1/Items"):
                    self._write_bytes(
                        200,
                        json.dumps(
                            {
                                "Items": [
                                    {"Type": "Movie", "Name": "Alpha", "ProviderIds": {"Tmdb": "101"}},
                                    {"Type": "Series", "Name": "BetaShow", "ProviderIds": {"Tvdb": "202"}},
                                ]
                            }
                        ).encode("utf-8"),
                    )
                elif self.path == "/api/v3/tag":
                    self._write_bytes(200, raw_state["get_tags_raw"])  # type: ignore[arg-type]
                elif self.path in ("/api/v3/movie", "/api/v3/series"):
                    self._write_bytes(200, json.dumps(raw_state["items"]).encode("utf-8"))
                else:
                    self._write_bytes(404, b"{}")

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    self.rfile.read(length)
                if self.path == "/api/v3/tag":
                    raw_state["tag_posts"] = int(raw_state["tag_posts"]) + 1  # type: ignore[arg-type]
                    self._write_bytes(int(raw_state["post_tag_code"]), raw_state["post_tag_raw"])  # type: ignore[arg-type]
                else:
                    self._write_bytes(404, b"{}")

            def do_PUT(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                raw_state["puts"] = int(raw_state["puts"]) + 1  # type: ignore[arg-type]
                body = json.loads(raw.decode("utf-8"))
                items = raw_state["items"]  # type: ignore[assignment]
                for it in items:  # type: ignore[union-attr]
                    if it["id"] == body.get("id"):
                        it["tags"] = list(body.get("tags") or [])
                self._write_bytes(200, raw)

            def log_message(self, *_a) -> None:
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _RawHandler)
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            jf = JellyfinApiClient(url, "synth-jf")
            malformed_get_payloads = [
                b'[{"id": true, "label": "keep-fav"}]',
                b'[{"id": 5, "label": "other"}, {"id": true, "label": "keep-fav"}]',
                b'[{"id": false, "label": "keep-fav"}]',
                b'[{"id": 0, "label": "keep-fav"}]',
                b'[{"id": -1, "label": "keep-fav"}]',
                b'[{"id": 1.5, "label": "keep-fav"}]',
                b'[{"id": 1.0, "label": "keep-fav"}]',
                b'[{"id": NaN, "label": "keep-fav"}]',
                b'[{"id": Infinity, "label": "keep-fav"}]',
                b'[{"id": "1", "label": "keep-fav"}]',
                b'[{"id": null, "label": "keep-fav"}]',
                b'[{"label": "keep-fav"}]',
                b'["not-a-dict"]',
                b'[{"id": 2, "label": "keep-fav"}, {"id": 2, "label": "other"}]',
                b'[{"id": 2, "label": "keep-fav"}, {"id": 3, "label": "KEEP-FAV"}]',
                b'[{"id": 2, "label": 123}]',
            ]
            malformed_post_payloads = [
                b'{"id": true, "label": "keep-fav"}',
                b'{"id": false, "label": "keep-fav"}',
                b'{"id": 0, "label": "keep-fav"}',
                b'{"id": -7, "label": "keep-fav"}',
                b'{"id": 1.5, "label": "keep-fav"}',
                b'{"id": 1.0, "label": "keep-fav"}',
                b'{"id": NaN, "label": "keep-fav"}',
                b'{"id": -Infinity, "label": "keep-fav"}',
                b'{"id": "9", "label": "keep-fav"}',
                b'{"id": null, "label": "keep-fav"}',
                b'{"label": "keep-fav"}',
                b'{"id": 9, "label": "different-tag"}',
                b"[]",
            ]

            for app_name in ("radarr", "sonarr"):
                active = ArrApiClient(url, "synth-arr", service=app_name)
                other_off = ArrApiClient("", "", service="sonarr" if app_name == "radarr" else "radarr")
                rad_arg, son_arg = (active, other_off) if app_name == "radarr" else (other_off, active)
                base_item = (
                    {"id": 10, "title": "Alpha", "tmdbId": 101, "tags": []}
                    if app_name == "radarr"
                    else {"id": 20, "title": "BetaShow", "tvdbId": 202, "tags": []}
                )

                # Malformed/ambiguous GET /api/v3/tag must fail closed with zero POST/PUT fallback.
                for raw_get in malformed_get_payloads:
                    with self.subTest(service=app_name, kind="get", payload=raw_get):
                        raw_state["get_tags_raw"] = raw_get
                        raw_state["tag_posts"] = 0
                        raw_state["puts"] = 0
                        raw_state["items"] = [dict(base_item, tags=[])]
                        self.assertIsNone(active.tags())
                        self.assertIsNone(active.ensure_tag("keep-fav"))
                        self.assertEqual(raw_state["tag_posts"], 0)
                        res = run_favorite_sync_task(
                            jellyfin=jf, radarr=rad_arg, sonarr=son_arg,
                            excluded_usernames=frozenset(), favorite_tag="keep-fav",
                            apply_actions=True, verify_readback=True,
                        )
                        self.assertFalse(res["ok"])
                        self.assertTrue(res["blocked"])
                        self.assertEqual(res["applied"], [])
                        self.assertEqual(res["errors"], [f"{app_name}:library_or_tags_unavailable"])
                        self.assertEqual((raw_state["tag_posts"], raw_state["puts"]), (0, 0))

                # Valid empty GET + malformed POST 201 must fail closed with zero PUTs and no false applied.
                raw_state["get_tags_raw"] = b"[]"
                for raw_post in malformed_post_payloads:
                    with self.subTest(service=app_name, kind="post", payload=raw_post):
                        raw_state["post_tag_raw"] = raw_post
                        raw_state["post_tag_code"] = 201
                        raw_state["tag_posts"] = 0
                        raw_state["puts"] = 0
                        raw_state["items"] = [dict(base_item, tags=[])]
                        res = run_favorite_sync_task(
                            jellyfin=jf, radarr=rad_arg, sonarr=son_arg,
                            excluded_usernames=frozenset(), favorite_tag="keep-fav",
                            apply_actions=True, verify_readback=True,
                        )
                        self.assertFalse(res["ok"])
                        self.assertEqual(res["errors"], [f"{app_name}:ensure_tag_failed"])
                        self.assertEqual(res["applied"], [])
                        self.assertEqual((raw_state["tag_posts"], raw_state["puts"]), (1, 0))

                # Positive control: valid POST 201 {"id": 9, "label": "keep-fav"} applies tag 9 and verifies readback.
                raw_state["get_tags_raw"] = b"[]"
                raw_state["post_tag_raw"] = b'{"id": 9, "label": "keep-fav"}'
                raw_state["tag_posts"] = 0
                raw_state["puts"] = 0
                raw_state["items"] = [dict(base_item, tags=[])]
                res_post_ok = run_favorite_sync_task(
                    jellyfin=jf, radarr=rad_arg, sonarr=son_arg,
                    excluded_usernames=frozenset(), favorite_tag="keep-fav",
                    apply_actions=True, verify_readback=True,
                )
                self.assertTrue(res_post_ok["ok"])
                self.assertEqual(res_post_ok["errors"], [])
                self.assertEqual(len(res_post_ok["applied"]), 1)
                self.assertEqual(raw_state["items"][0]["tags"], [9])  # type: ignore[index]
                self.assertEqual((raw_state["tag_posts"], raw_state["puts"]), (1, 1))

                # Positive control: valid GET tags reuses id 9 with zero POST calls.
                raw_state["get_tags_raw"] = b'[{"id": 9, "label": "keep-fav"}, {"id": 12, "label": "other"}]'
                raw_state["tag_posts"] = 0
                raw_state["puts"] = 0
                raw_state["items"] = [dict(base_item, tags=[])]
                self.assertEqual(active.tags(), {9: "keep-fav", 12: "other"})
                self.assertEqual(active.ensure_tag("keep-fav"), 9)
                self.assertEqual(raw_state["tag_posts"], 0)
                res_get_ok = run_favorite_sync_task(
                    jellyfin=jf, radarr=rad_arg, sonarr=son_arg,
                    excluded_usernames=frozenset(), favorite_tag="keep-fav",
                    apply_actions=True, verify_readback=True,
                )
                self.assertTrue(res_get_ok["ok"])
                self.assertEqual(raw_state["items"][0]["tags"], [9])  # type: ignore[index]
                self.assertEqual((raw_state["tag_posts"], raw_state["puts"]), (0, 1))
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)

    def test_http_client_closes_httperror_on_404_500_429_and_raw(self) -> None:
        hits = {"retry429": 0}

        class _ErrHandler(BaseHTTPRequestHandler):
            def _send(self, code: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/e404":
                    self._send(404, b'{"error":"missing"}')
                elif self.path == "/e500":
                    self._send(500, b'{"error":"boom"}')
                elif self.path == "/e429_recover":
                    hits["retry429"] += 1
                    if hits["retry429"] == 1:
                        self._send(429, b'{"error":"slow"}', {"Retry-After": "0"})
                    else:
                        self._send(200, b'{"ok":true}', {"Content-Type": "application/json"})
                elif self.path == "/e429_persist":
                    self._send(429, b'{"error":"still-slow"}', {"Retry-After": "0"})
                else:
                    self._send(404, b"{}")

            def log_message(self, *_a) -> None:
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _ErrHandler)
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        orig_close = urllib.error.HTTPError.close
        closed_codes: list[int] = []
        close_counts_at_sleep: list[int] = []
        unraisables: list[object] = []
        prev_unraisable = sys.unraisablehook

        def _spy_close(self_exc: urllib.error.HTTPError) -> None:
            closed_codes.append(int(self_exc.code))
            orig_close(self_exc)

        def _record_sleep(_sec: float) -> None:
            close_counts_at_sleep.append(len(closed_codes))

        sys.unraisablehook = lambda args: unraisables.append(args.exc_value or args.object)
        try:
            sh = ServiceHealth(("radarr",))
            hc = HttpClient(health=sh, sleep_fn=_record_sleep)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                with mock.patch.object(urllib.error.HTTPError, "close", new=_spy_close):
                    st404, p404, e404 = hc.request("GET", f"{url}/e404", service="radarr", max_retries=0)
                    st500, p500, e500 = hc.request("GET", f"{url}/e500", service="radarr", max_retries=0)
                    st_rec, p_rec, e_rec = hc.request("GET", f"{url}/e429_recover", service="radarr", max_retries=1)
                    st_per, p_per, e_per = hc.request("GET", f"{url}/e429_persist", service="radarr", max_retries=1)
                    raw404 = hc.request_raw("GET", f"{url}/e404")
                    raw500 = hc.request_raw("GET", f"{url}/e500")
                gc.collect()
            self.assertEqual((st404, p404), (404, None))
            self.assertIn("HTTP 404", e404 or "")
            self.assertEqual((st500, p500), (500, None))
            self.assertIn("HTTP 500", e500 or "")
            self.assertEqual((st_rec, p_rec, e_rec), (200, {"ok": True}, None))
            self.assertEqual((st_per, p_per), (429, None))
            self.assertIn("HTTP 429", e_per or "")
            self.assertEqual(raw404[0], 404)
            self.assertEqual(raw500[0], 500)
            self.assertEqual(closed_codes, [404, 500, 429, 429, 429, 404, 500])
            # Both retry sleeps ran strictly after closing the corresponding 429 HTTPError.
            self.assertEqual(close_counts_at_sleep, [3, 4])
            # ServiceHealth semantics preserved: 404 neutral; 500 + 429 persist => 2 errors, recovery reset it to 0 then 1.
            self.assertEqual(sh._state["radarr"]["consecutive_errors"], 1)
            self.assertEqual([w for w in caught if issubclass(w.category, ResourceWarning)], [])
            self.assertEqual(unraisables, [])
        finally:
            sys.unraisablehook = prev_unraisable
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
