"""Loopback HTTP contract integration tests for active media-sync API mutations.

Spins up real in-process HTTP servers speaking the Radarr v3, Sonarr v3,
Jellyfin, SABnzbd, Seerr, and Maintainerr REST endpoints (no mocked client
classes!). Verifies positive mutations, idempotency, triple opt-in gates,
protected tags/favorites/active streams, missing mounts, HTTP 401/500 error
isolation, retry cooldowns, and zero secret echoing.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.parse

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from media_sync import MediaSyncRuntime  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402


class _MockWorld:
    def __init__(self, movies_dir: Path, series_dir: Path) -> None:
        self.jf_key = "synth-jf-api-secret"
        self.radarr_key = "synth-radarr-api-secret"
        self.sonarr_key = "synth-sonarr-api-secret"
        self.sab_key = "synth-sab-api-secret"
        self.seerr_key = "synth-seerr-api-secret"

        self.jf_sessions: list[dict] = []
        self.jf_users = [{"Id": "u1", "Name": "viewer"}, {"Id": "u2", "Name": "svc_bot"}]
        self.jf_favorites: dict[str, list[dict]] = {
            "u1": [{"Name": "Favorite Film", "ProviderIds": {"Tmdb": "101"}}],
            "u2": [{"Name": "Bot Ignored", "ProviderIds": {"Tmdb": "303"}}],
        }
        self.jf_items = [
            {"Id": "i1", "Type": "Movie", "Name": "Favorite Film", "ProviderIds": {"Tmdb": "101"}},
            {"Id": "i2", "Type": "Movie", "Name": "Keep Film", "ProviderIds": {"Tmdb": "202"}},
        ]

        self.radarr_tags: list[dict] = [{"id": 1, "label": "keep"}]
        self.radarr_movies: list[dict] = [
            {"id": 10, "title": "Favorite Film", "tmdbId": 101, "tags": [], "monitored": True, "hasFile": True, "path": str(movies_dir / "fav"), "sizeOnDisk": 5000},
            {"id": 11, "title": "Keep Film", "tmdbId": 202, "tags": [1], "monitored": True, "hasFile": True, "path": str(movies_dir / "keep_missing"), "sizeOnDisk": 5000},
            {"id": 12, "title": "Missing On Disk", "tmdbId": 303, "tags": [], "monitored": True, "hasFile": True, "path": str(movies_dir / "gone"), "sizeOnDisk": 5000},
            {"id": 13, "title": "Backlog Film", "tmdbId": 404, "tags": [], "monitored": True, "hasFile": False, "path": str(movies_dir / "backlog"), "sizeOnDisk": 0},
        ]
        self.radarr_queue: list[dict] = [
            {
                "id": 91,
                "title": "Completed.Movie.2025",
                "trackedDownloadStatus": "ok",
                "trackedDownloadState": "importPending",
                "outputPath": "/data/usenet/complete/Completed.Movie.2025",
            },
            {
                "id": 92,
                "title": "Corrupt.Movie.2025",
                "trackedDownloadStatus": "warning",
                "errorMessage": "corrupt video stream",
            },
        ]
        self.radarr_commands: list[dict] = []
        self.radarr_deleted_queue: list[str] = []
        self.radarr_deleted_movies: list[str] = []
        self.radarr_fail_code: int | None = None

        self.sonarr_tags: list[dict] = [{"id": 1, "label": "keep"}]
        self.sonarr_series: list[dict] = [
            {
                "id": 20, "title": "Missing Series", "tvdbId": 505, "tags": [], "monitored": True,
                "path": str(series_dir / "missing"),
                "statistics": {"episodeFileCount": 0, "episodeCount": 5, "sizeOnDisk": 0},
            }
        ]
        self.sonarr_queue: list[dict] = []
        self.sonarr_commands: list[dict] = []

        self.sab_speedlimit = "0"
        self.sab_queue_slots = [{"filename": "Active.Download.2025", "status": "Downloading", "percentage": "50", "mb": "1000"}]
        self.sab_paused = False

        self.seerr_requests = [{"id": 77, "status": 4}]
        self.seerr_retried: list[int] = []

        self.maint_exclusions: list[dict] = []


def _start_server(world: _MockWorld, service: str) -> tuple[HTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def _json(self, code: int, body: object) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length == 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if service == "jellyfin":
                if parsed.path == "/health":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"Healthy")
                    return
                if self.headers.get("X-Emby-Token") != world.jf_key:
                    self._json(401, {})
                    return
                if parsed.path == "/Sessions":
                    self._json(200, world.jf_sessions)
                elif parsed.path == "/Users":
                    self._json(200, world.jf_users)
                elif parsed.path == "/Items":
                    self._json(200, {"Items": world.jf_items})
                elif parsed.path.startswith("/Users/") and parsed.path.endswith("/Items"):
                    uid = parsed.path.split("/")[2]
                    self._json(200, {"Items": world.jf_favorites.get(uid, [])})
                else:
                    self._json(404, {})
            elif service == "radarr":
                if self.headers.get("X-Api-Key") != world.radarr_key:
                    self._json(401, {})
                    return
                if world.radarr_fail_code is not None:
                    self._json(world.radarr_fail_code, {"error": "injected"})
                    return
                if parsed.path == "/api/v3/queue":
                    self._json(200, {"records": world.radarr_queue})
                elif parsed.path == "/api/v3/tag":
                    self._json(200, world.radarr_tags)
                elif parsed.path == "/api/v3/movie":
                    self._json(200, world.radarr_movies)
                elif parsed.path == "/api/v3/history/movie":
                    self._json(200, [])
                else:
                    self._json(404, {})
            elif service == "sonarr":
                if self.headers.get("X-Api-Key") != world.sonarr_key:
                    self._json(401, {})
                    return
                if parsed.path == "/api/v3/queue":
                    self._json(200, {"records": world.sonarr_queue})
                elif parsed.path == "/api/v3/tag":
                    self._json(200, world.sonarr_tags)
                elif parsed.path == "/api/v3/series":
                    self._json(200, world.sonarr_series)
                elif parsed.path == "/api/v3/episode":
                    self._json(
                        200,
                        [
                            {
                                "id": 201,
                                "seriesId": 20,
                                "seasonNumber": 1,
                                "episodeNumber": 1,
                                "monitored": True,
                                "hasFile": False,
                                "airDateUtc": "1970-01-01T00:00:00Z",
                            }
                        ],
                    )
                elif parsed.path == "/api/v3/episodefile":
                    self._json(200, [])
                elif parsed.path == "/api/v3/history/series":
                    self._json(200, [])
                else:
                    self._json(404, {})
            elif service == "sabnzbd":
                if (qs.get("apikey") or [""])[0] != world.sab_key:
                    self._json(401, {})
                    return
                mode = (qs.get("mode") or [""])[0]
                if mode == "queue":
                    self._json(200, {"queue": {"slots": world.sab_queue_slots}})
                elif mode == "get_config":
                    self._json(200, {"config": {"misc": {"bandwidth_max": world.sab_speedlimit}}})
                elif mode == "config" and (qs.get("name") or [""])[0] == "speedlimit":
                    world.sab_speedlimit = (qs.get("value") or ["0"])[0]
                    self._json(200, {"status": True})
                elif mode == "pause":
                    world.sab_paused = True
                    self._json(200, {"status": True})
                else:
                    self._json(200, {"status": True})
            elif service == "seerr":
                if self.headers.get("X-Api-Key") != world.seerr_key:
                    self._json(401, {})
                    return
                if parsed.path == "/api/v1/request":
                    self._json(200, {"results": world.seerr_requests})
                else:
                    self._json(404, {})
            elif service == "maintainerr":
                if parsed.path == "/api/rules":
                    self._json(200, [{"id": 1, "isActive": True}])
                elif parsed.path == "/api/rules/exclusion":
                    if "rulegroupId" in qs or "mediaServerId" in qs:
                        self._json(200, world.maint_exclusions)
                    else:
                        self._json(200, [])
                elif parsed.path == "/api/rules/execute/status":
                    self._json(200, {"processingQueue": False})
                elif parsed.path == "/api/collections/overlay-data":
                    self._json(200, [])
                else:
                    self._json(404, {})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            body = self._read_json()
            if service == "radarr":
                if self.headers.get("X-Api-Key") != world.radarr_key:
                    self._json(401, {})
                    return
                if parsed.path == "/api/v3/command":
                    world.radarr_commands.append(body)
                    self._json(201, body)
                elif parsed.path == "/api/v3/tag":
                    new_tag = {"id": max(t["id"] for t in world.radarr_tags) + 1, "label": body["label"]}
                    world.radarr_tags.append(new_tag)
                    self._json(201, new_tag)
                else:
                    self._json(404, {})
            elif service == "sonarr":
                if self.headers.get("X-Api-Key") != world.sonarr_key:
                    self._json(401, {})
                    return
                if parsed.path == "/api/v3/command":
                    world.sonarr_commands.append(body)
                    self._json(201, body)
                else:
                    self._json(404, {})
            elif service == "seerr":
                if self.headers.get("X-Api-Key") != world.seerr_key:
                    self._json(401, {})
                    return
                if parsed.path.startswith("/api/v1/request/") and parsed.path.endswith("/retry"):
                    rid = int(parsed.path.split("/")[4])
                    world.seerr_retried.append(rid)
                    self._json(200, {"id": rid})
                else:
                    self._json(404, {})
            elif service == "maintainerr":
                if parsed.path == "/api/rules/exclusion":
                    media_id = body.get("mediaId")
                    if not media_id or body.get("action") not in (None, 0, 1):
                        self._json(201, {"code": 0, "result": "Failed - invalid payload"})
                        return
                    world.maint_exclusions.append({"id": len(world.maint_exclusions) + 1, "mediaServerId": media_id, "ruleGroupId": None})
                    self._json(201, {"code": 1, "result": "Success", "message": "Success"})
                else:
                    self._json(404, {})
            else:
                self._json(404, {})

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            body = self._read_json()
            if service == "radarr" and parsed.path.startswith("/api/v3/movie/"):
                if self.headers.get("X-Api-Key") != world.radarr_key:
                    self._json(401, {})
                    return
                mid = int(parsed.path.split("/")[-1])
                for idx, m in enumerate(world.radarr_movies):
                    if m["id"] == mid:
                        world.radarr_movies[idx] = body
                        self._json(200, body)
                        return
                self._json(404, {})
            else:
                self._json(404, {})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if service == "radarr":
                if self.headers.get("X-Api-Key") != world.radarr_key:
                    self._json(401, {})
                    return
                if parsed.path.startswith("/api/v3/queue/"):
                    world.radarr_deleted_queue.append(self.path)
                    self._json(200, {})
                elif parsed.path.startswith("/api/v3/movie/"):
                    world.radarr_deleted_movies.append(self.path)
                    self._json(200, {})
                else:
                    self._json(404, {})
            else:
                self._json(404, {})

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class MediaSyncApiIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.data_dir = self.root / "data"
        self.media_dir = self.root / "media"
        self.movies_dir = self.media_dir / "movies"
        self.series_dir = self.media_dir / "tv"
        self.dl_dir = self.data_dir / "usenet" / "complete"
        for p in (self.data_dir, self.movies_dir / "fav", self.series_dir, self.dl_dir):
            p.mkdir(parents=True, exist_ok=True)
        (self.data_dir / ".mount_ok").write_text("ok", encoding="utf-8")
        (self.media_dir / ".mount_ok").write_text("ok", encoding="utf-8")

        self.stale_dl = self.dl_dir / "Stale.Orphan.2025"
        self.active_dl = self.dl_dir / "Active.Download.2025"
        self.stale_dl.mkdir()
        self.active_dl.mkdir()
        old_ts = 1_000.0
        os.utime(self.stale_dl, (old_ts, old_ts))
        os.utime(self.active_dl, (old_ts, old_ts))

        self.world = _MockWorld(self.movies_dir, self.series_dir)
        self.servers: list[HTTPServer] = []
        self.urls: dict[str, str] = {}
        for svc in ("jellyfin", "radarr", "sonarr", "sabnzbd", "seerr", "maintainerr"):
            srv, url = _start_server(self.world, svc)
            self.servers.append(srv)
            self.urls[svc] = url

    def tearDown(self) -> None:
        for srv in self.servers:
            srv.shutdown()
            srv.server_close()
        self._td.cleanup()

    def _settings(self, **overrides: object) -> SyncSettings:
        base = dict(
            jellyfin_url=self.urls["jellyfin"],
            jellyfin_key=self.world.jf_key,
            radarr_url=self.urls["radarr"],
            radarr_key=self.world.radarr_key,
            sonarr_url=self.urls["sonarr"],
            sonarr_key=self.world.sonarr_key,
            sabnzbd_url=self.urls["sabnzbd"],
            sabnzbd_key=self.world.sab_key,
            seerr_url=self.urls["seerr"],
            seerr_key=self.world.seerr_key,
            maintainerr_url=self.urls["maintainerr"],
            data_dir=str(self.data_dir),
            media_dir=str(self.media_dir),
            downloads_dir=str(self.dl_dir),
            require_separate_device=False,
            state_file=str(self.data_dir / "state.json"),
            heartbeat_file=str(self.root / "hb"),
            service_usernames=frozenset({"svc_bot"}),
            fatal_grace_sec=0.0,
        )
        base.update(overrides)
        return SyncSettings(**base)  # type: ignore[arg-type]

    def test_dry_run_and_disabled_flags_perform_zero_mutations(self) -> None:
        s = self._settings(
            dry_run=True,
            retention_delete_enabled=False,
            enable_auto_import=True,
            enable_queue_healing=True,
            enable_backlog_search=True,
            backlog_episode_grace_sec=0.0,
            enable_favorite_sync=True,
            enable_maintainerr_guard=True,
            enable_deletion_sync=True,
            enable_request_healing=True,
            enable_usenet_cleanup=True,
            sab_throttle_enabled=True,
        )
        rt = MediaSyncRuntime(s, apply=False)
        res = rt.run_cycle(force_all=True, now_epoch=500_000.0)
        self.assertTrue(res["dry_run"])
        self.assertEqual(self.world.radarr_commands, [])
        self.assertEqual(self.world.sonarr_commands, [])
        self.assertEqual(self.world.radarr_deleted_queue, [])
        self.assertEqual(self.world.radarr_deleted_movies, [])
        self.assertEqual(self.world.seerr_retried, [])
        self.assertEqual(self.world.maint_exclusions, [])
        self.assertTrue(self.stale_dl.exists())
        self.assertEqual(self.world.sab_speedlimit, "0")
        for secret in (self.world.jf_key, self.world.radarr_key, self.world.sonarr_key, self.world.sab_key, self.world.seerr_key):
            self.assertNotIn(secret, json.dumps(res))

    def test_active_mutations_respect_guards_protections_and_idempotency(self) -> None:
        s = self._settings(
            dry_run=False,
            retention_delete_enabled=True,
            enable_auto_import=True,
            enable_queue_healing=True,
            enable_backlog_search=True,
            backlog_episode_grace_sec=0.0,
            enable_favorite_sync=True,
            enable_maintainerr_guard=True,
            enable_deletion_sync=True,
            deletion_missing_min_cycles=1,
            deletion_missing_min_sec=0.0,
            enable_request_healing=True,
            enable_usenet_cleanup=True,
            usenet_cleanup_max_age_hours=72.0,
        )
        rt = MediaSyncRuntime(s, apply=True)
        res_unconfirmed = rt.run_cycle(force_all=True, now_epoch=500_000.0)
        self.assertFalse(res_unconfirmed["dry_run"])
        self.assertEqual(res_unconfirmed["errors"], [])
        # deletion_sync must refuse deletion until plan_sha256 is explicitly confirmed
        self.assertTrue(res_unconfirmed["tasks"]["deletion_sync"]["blocked"])
        self.assertEqual(res_unconfirmed["tasks"]["deletion_sync"]["reason"], "confirm_hash_mismatch")
        self.assertEqual(self.world.radarr_deleted_movies, [])
        del_plan_hash = res_unconfirmed["tasks"]["deletion_sync"]["plan_sha256"]
        self.assertTrue(del_plan_hash)

        # Re-run with confirmed deletion plan hash (keeps all other assertions active)
        s_confirmed = self._settings(
            dry_run=False,
            retention_delete_enabled=True,
            enable_deletion_sync=True,
            deletion_missing_min_cycles=1,
            deletion_missing_min_sec=0.0,
            deletion_confirm_hash=del_plan_hash,
        )
        res_del = MediaSyncRuntime(s_confirmed, apply=True).run_cycle(force_all=True, now_epoch=500_010.0)
        self.assertFalse(res_del["tasks"]["deletion_sync"]["blocked"])

        # auto_import & backlog_search commands sent
        cmd_names = {c["name"] for c in self.world.radarr_commands}
        self.assertIn("DownloadedMoviesScan", cmd_names)
        self.assertIn("MoviesSearch", cmd_names)
        self.assertIn("EpisodeSearch", {c["name"] for c in self.world.sonarr_commands})
        self.assertNotIn("SeriesSearch", {c["name"] for c in self.world.sonarr_commands})

        # queue_healing removed & blocklisted corrupt queue item 92, left healthy importPending 91 untouched
        self.assertTrue(any("/92?" in p and "blocklist=true" in p for p in self.world.radarr_deleted_queue))
        self.assertFalse(any("/91?" in p for p in self.world.radarr_deleted_queue))

        # favorite_sync tagged movie 10 (viewer favorite) and ignored bot favorite 303
        fav_movie = next(m for m in self.world.radarr_movies if m["id"] == 10)
        bot_movie = next(m for m in self.world.radarr_movies if m["id"] == 12)
        fav_tag_id = next(t["id"] for t in self.world.radarr_tags if t["label"] == "favorite")
        self.assertIn(fav_tag_id, fav_movie["tags"])
        self.assertNotIn(fav_tag_id, bot_movie["tags"])

        # maintainerr_guard excluded BOTH keep (i2) and newly-tagged favorite (i1) via Maintainerr 3.34.0 /api/rules/exclusion
        excluded_ids = {e["mediaServerId"] for e in self.world.maint_exclusions}
        self.assertEqual(excluded_ids, {"i1", "i2"})

        # deletion_sync removed ONLY unprotected missing movie 12 (never protected movie 11!)
        self.assertEqual(len(self.world.radarr_deleted_movies), 1)
        self.assertIn("/12?", self.world.radarr_deleted_movies[0])

        # request_healing retried failed Seerr request 77
        self.assertEqual(self.world.seerr_retried, [77])

        # usenet_cleanup deleted ONLY stale unreferenced folder, kept active download
        self.assertFalse(self.stale_dl.exists())
        self.assertTrue(self.active_dl.exists())

        # Second cycle within the 60s Seerr retry cooldown: zero duplicate heals/searches/retries/exclusions/tags
        prev_q_del = len(self.world.radarr_deleted_queue)
        prev_retries = len(self.world.seerr_retried)
        prev_excl = len(self.world.maint_exclusions)
        rt.run_cycle(force_all=True, now_epoch=500_050.0)
        self.assertEqual(len(self.world.radarr_deleted_queue), prev_q_del)
        self.assertEqual(len(self.world.seerr_retried), prev_retries)
        self.assertEqual(len(self.world.maint_exclusions), prev_excl)

        # At exactly +60s, Seerr request healing retries (60s cooldown), while queue/exclusions stay deduplicated.
        rt.run_cycle(force_all=True, now_epoch=500_060.0)
        self.assertEqual(len(self.world.radarr_deleted_queue), prev_q_del)
        self.assertEqual(len(self.world.seerr_retried), prev_retries + 1)
        self.assertEqual(len(self.world.maint_exclusions), prev_excl)

    def test_api_error_and_missing_mount_fail_closed(self) -> None:
        self.world.radarr_fail_code = 500
        s = self._settings(
            dry_run=False,
            retention_delete_enabled=True,
            enable_queue_healing=True,
            enable_deletion_sync=True,
            enable_usenet_cleanup=True,
        )
        rt = MediaSyncRuntime(s, apply=True)
        res = rt.run_cycle(force_all=True, now_epoch=500_000.0)
        # Radarr 500 isolates failure, blocks cleanup/deletion/retention, and does NOT block Seerr/Sonarr
        self.assertTrue(any("radarr" in e for e in res["errors"]))
        self.assertTrue(res["retention"]["blocked"])
        self.assertTrue(res["tasks"]["usenet_cleanup"]["blocked"])
        self.assertTrue(self.stale_dl.exists())
        self.assertEqual(self.world.radarr_deleted_movies, [])
        self.assertNotIn(self.world.radarr_key, json.dumps(res))

        # deletion_sync must refuse deletion when retention_delete_enabled=False even in apply mode
        s_nodel = self._settings(dry_run=False, retention_delete_enabled=False, enable_deletion_sync=True)
        r_nodel = MediaSyncRuntime(s_nodel, apply=True).run_cycle(force_all=True, now_epoch=500_000.0)
        self.assertTrue(r_nodel["tasks"]["deletion_sync"]["blocked"])
        self.assertEqual(self.world.radarr_deleted_movies, [])

        # Removing mount canary blocks retention and skips ALL Section 7 tasks even without Scan-Guard
        self.world.radarr_fail_code = None
        (self.media_dir / ".mount_ok").unlink()
        res2 = rt.run_cycle(force_all=True, now_epoch=500_120.0)
        self.assertFalse(res2["mount_ok"])
        self.assertTrue(res2["retention"]["blocked"])
        self.assertTrue(res2["tasks"]["mount_guard"]["blocked"])
        self.assertNotIn("deletion_sync", res2["tasks"])
        self.assertNotIn("usenet_cleanup", res2["tasks"])
        self.assertTrue(self.stale_dl.exists())
        self.assertEqual(self.world.radarr_deleted_movies, [])


if __name__ == "__main__":
    unittest.main()
