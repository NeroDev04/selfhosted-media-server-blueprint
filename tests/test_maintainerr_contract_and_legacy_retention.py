"""Maintainerr 3.34.0 API contract & MediaSyncRuntime legacy-retention elimination E2E tests."""

from __future__ import annotations

import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.parse

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import media_sync  # noqa: E402
from toolkit.sync_auto_retention import run_auto_retention_task  # noqa: E402
from toolkit.sync_clients import MaintainerrClient  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_tasks import run_maintainerr_guard_task  # noqa: E402

UTC = datetime.timezone.utc


class _FakeWorld:
    def __init__(self, movies_dir: Path) -> None:
        self.jf_key = "synth-jf-key"
        self.arr_key = "synth-arr-key"
        self.sab_key = "synth-sab-key"
        self.movies_dir = movies_dir

        self.legacy_404_hits: list[str] = []
        self.paramless_excl_hits = 0
        self.ms_excl_queries: list[str] = []
        self.ms_excl_fail_ids: set[str] = set()
        self.maint_rule_groups = [{"id": 1, "isActive": True}, {"id": 2, "isActive": True}]
        self.maint_exclusions: list[dict] = []
        self.maint_collections: list[dict] = []
        self.maint_col_media: dict[int, list[dict]] = {}
        self.maint_removed: list[dict] = []
        self.maint_exclude_posts: list[dict] = []
        self.maint_exclude_fail_ids: set[str] = set()
        self.maint_fail_code: int | None = None
        self.maint_lock_busy = False

        self.jf_users: list[dict] = [
            {"Id": "u1", "Name": "viewer1", "Policy": {"IsDisabled": False}},
            {"Id": "u2", "Name": "viewer2", "Policy": {"IsDisabled": False}},
            {"Id": "u3", "Name": "disabled", "Policy": {"IsDisabled": True}},
        ]
        self.jf_catalog: list[dict] = []
        self.jf_watch_items: dict[str, list[dict]] = {"u1": [], "u2": [], "u3": []}
        self.jf_sessions: list[dict] = []
        self.jf_users_fail = False
        self.jf_sessions_fail = False

        self.radarr_tags: list[dict] = [{"id": 1, "label": "keep"}]
        self.radarr_movies: list[dict] = []
        self.radarr_history: dict[int, list[dict]] = {}
        self.radarr_deletes: list[tuple[int, str]] = []

        self.sonarr_tags: list[dict] = [{"id": 1, "label": "keep"}]
        self.sonarr_series: list[dict] = []

        self.sab_pauses = 0
        self.sab_resumes = 0
        self.sab_slots: list[dict] = []


def _start_world_server(world: _FakeWorld, service: str) -> tuple[HTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def _json(self, code: int, body: object | None) -> None:
            self.send_response(code)
            if body is None:
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            raw = json.dumps(body).encode("utf-8")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if service == "maintainerr":
                if parsed.path == "/api/exclusions":
                    world.legacy_404_hits.append(f"GET {self.path}")
                    self._json(404, {"message": "Cannot GET /api/exclusions"})
                    return
                if world.maint_fail_code is not None:
                    self._json(world.maint_fail_code, {"error": "injected"})
                    return
                if parsed.path == "/api/app/status":
                    self._json(200, {"version": "3.34.0"})
                elif parsed.path == "/api/rules":
                    self._json(200, world.maint_rule_groups)
                elif parsed.path == "/api/rules/execute/status":
                    self._json(200, {"processingQueue": False})
                elif parsed.path == "/api/rules/exclusion":
                    # Exact Maintainerr 3.34.0 rules.service.ts:1788-1823 behavior!
                    if "rulegroupId" in qs:
                        rg_id = int(qs["rulegroupId"][0])
                        out = [e for e in world.maint_exclusions if e.get("ruleGroupId") in (None, rg_id)]
                        self._json(200, out)
                    elif "mediaServerId" in qs:
                        ms = qs["mediaServerId"][0]
                        world.ms_excl_queries.append(ms)
                        if ms in world.ms_excl_fail_ids:
                            self._json(500, {"error": "injected"})
                            return
                        out = [e for e in world.maint_exclusions if e.get("mediaServerId") == ms or e.get("parent") == ms]
                        self._json(200, out)
                    else:
                        world.paramless_excl_hits += 1
                        self._json(200, [])
                elif parsed.path == "/api/collections/overlay-data":
                    self._json(200, world.maint_collections)
                elif parsed.path.startswith("/api/collections/media/") and "/content/" in parsed.path:
                    parts = parsed.path.split("/")
                    cid = int(parts[4])
                    page = int(parts[6])
                    size = int((qs.get("size") or ["500"])[0])
                    items = world.maint_col_media.get(cid, [])
                    start = (page - 1) * size
                    self._json(200, {"items": items[start : start + size], "totalSize": len(items)})
                elif parsed.path.startswith("/api/collections/exclusions/") and "/content/" in parsed.path:
                    self._json(200, {"items": [], "totalSize": 0})
                else:
                    self._json(404, {})
            elif service == "jellyfin":
                if parsed.path == "/health":
                    self._json(200, {"status": "ok"})
                elif self.headers.get("X-Emby-Token") != world.jf_key:
                    self._json(401, {})
                elif parsed.path == "/Users":
                    if world.jf_users_fail:
                        self._json(500, {})
                    else:
                        self._json(200, world.jf_users)
                elif parsed.path == "/Sessions":
                    if world.jf_sessions_fail:
                        self._json(500, {})
                    else:
                        self._json(200, world.jf_sessions)
                elif parsed.path == "/Items":
                    if "Ids" in qs:
                        want = set(qs["Ids"][0].split(","))
                        self._json(200, {"Items": [x for x in world.jf_catalog if str(x.get("Id")) in want]})
                    else:
                        raw_types = (qs.get("IncludeItemTypes") or [""])[0]
                        if raw_types:
                            allowed = {t.strip() for t in raw_types.split(",") if t.strip()}
                            filtered = [x for x in world.jf_catalog if x.get("Type") in allowed]
                        else:
                            filtered = world.jf_catalog
                        self._json(200, {"Items": filtered})
                elif parsed.path.startswith("/Users/") and parsed.path.endswith("/Items"):
                    uid = parsed.path.split("/")[2]
                    items = world.jf_watch_items.get(uid, [])
                    if (qs.get("Filters") or [""])[0] == "IsFavorite":
                        items = [x for x in items if (x.get("UserData") or {}).get("IsFavorite")]
                    self._json(200, {"Items": items})
                else:
                    self._json(404, {})
            elif service == "radarr":
                if self.headers.get("X-Api-Key") != world.arr_key:
                    self._json(401, {})
                elif parsed.path == "/api/v3/movie":
                    self._json(200, world.radarr_movies)
                elif parsed.path == "/api/v3/tag":
                    self._json(200, world.radarr_tags)
                elif parsed.path == "/api/v3/queue":
                    self._json(200, {"records": []})
                elif parsed.path == "/api/v3/history/movie":
                    mid = int((qs.get("movieId") or ["0"])[0])
                    self._json(200, world.radarr_history.get(mid, []))
                else:
                    self._json(404, {})
            elif service == "sonarr":
                if self.headers.get("X-Api-Key") != world.arr_key:
                    self._json(401, {})
                elif parsed.path == "/api/v3/series":
                    self._json(200, world.sonarr_series)
                elif parsed.path == "/api/v3/tag":
                    self._json(200, world.sonarr_tags)
                elif parsed.path == "/api/v3/queue":
                    self._json(200, {"records": []})
                elif parsed.path in ("/api/v3/episode", "/api/v3/episodefile", "/api/v3/history/series"):
                    self._json(200, [])
                else:
                    self._json(404, {})
            elif service == "sabnzbd":
                if (qs.get("apikey") or [""])[0] != world.sab_key:
                    self._json(401, {})
                    return
                mode = (qs.get("mode") or [""])[0]
                if mode == "queue":
                    self._json(200, {"queue": {"slots": world.sab_slots, "speedlimit_abs": "0"}})
                elif mode == "pause":
                    world.sab_pauses += 1
                    self._json(200, {"status": True})
                elif mode == "resume":
                    world.sab_resumes += 1
                    self._json(200, {"status": True})
                else:
                    self._json(200, {"status": True})
            else:
                self._json(404, {})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            body = self._body()
            if service == "maintainerr":
                if parsed.path == "/api/exclusions":
                    world.legacy_404_hits.append(f"POST {self.path}")
                    self._json(404, {"message": "Cannot POST /api/exclusions"})
                    return
                if world.maint_fail_code is not None:
                    self._json(world.maint_fail_code, {"error": "injected"})
                    return
                if parsed.path == "/api/rules/exclusion":
                    if world.maint_lock_busy:
                        self._json(409, {"message": "Collection handling is already running."})
                        return
                    media_id = body.get("mediaId")
                    if not isinstance(media_id, str) or not media_id.strip():
                        self._json(201, {"code": 0, "result": "Failed - no metadata"})
                        return
                    if body.get("action", 0) not in (0, 1):
                        self._json(201, {"code": 0, "result": "Failed - invalid action"})
                        return
                    if media_id in world.maint_exclude_fail_ids:
                        self._json(201, {"code": 0, "result": "Failed - no metadata"})
                        return
                    world.maint_exclude_posts.append(body)
                    world.maint_exclusions.append(
                        {"id": len(world.maint_exclusions) + 1, "mediaServerId": media_id, "ruleGroupId": None}
                    )
                    self._json(201, {"code": 1, "result": "Success", "message": "Success"})
                elif parsed.path == "/api/collections/remove":
                    cid = body.get("collectionId")
                    media = body.get("media")
                    if type(cid) is not int or cid <= 0 or not isinstance(media, list) or not all(
                        isinstance(m, dict) and isinstance(m.get("mediaServerId"), str) and m["mediaServerId"].strip()
                        for m in media
                    ):
                        self._json(400, {"message": "Zod validation failed"})
                        return
                    world.maint_removed.append(body)
                    # Maintainerr 3.34.0 collections.controller.ts:326 returns void (201 empty body)
                    self._json(201, None)
                else:
                    self._json(404, {})
            else:
                self._json(404, {})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if service == "radarr" and parsed.path.startswith("/api/v3/movie/"):
                mid = int(parsed.path.split("/")[4])
                world.radarr_deletes.append((mid, self.path))
                for m in list(world.radarr_movies):
                    if m.get("id") == mid:
                        mfile = (m.get("movieFile") or {}).get("path")
                        if mfile and Path(mfile).exists():
                            Path(mfile).unlink()
                        world.radarr_movies.remove(m)
                self._json(200, {})
            else:
                self._json(404, {})

        def log_message(self, _fmt: str, *_args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


class TestMaintainerr3340ContractAndLegacyRetention(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.data = self.root / "data"
        self.media = self.root / "media"
        self.movies_dir = self.media / "movies"
        self.data.mkdir(parents=True)
        self.movies_dir.mkdir(parents=True)
        (self.data / ".mount_ok").write_text("ok\n", encoding="utf-8")
        (self.media / ".mount_ok").write_text("ok\n", encoding="utf-8")

        self.world = _FakeWorld(self.movies_dir)
        self._servers: list[HTTPServer] = []
        self.urls: dict[str, str] = {}
        for svc in ("maintainerr", "jellyfin", "radarr", "sonarr", "sabnzbd"):
            srv, url = _start_world_server(self.world, svc)
            self._servers.append(srv)
            self.urls[svc] = url

    def tearDown(self) -> None:
        for srv in self._servers:
            srv.shutdown()
            srv.server_close()
        self._td.cleanup()

    def _mk_movie(self, mid: int, title: str, tmdb: int, *, date_added: str, tags: list[int] | None = None) -> Path:
        mdir = self.movies_dir / title.replace(" ", "_")
        mdir.mkdir(parents=True, exist_ok=True)
        mfile = mdir / "video.mkv"
        mfile.write_bytes(b"S" * 32)
        self.world.radarr_movies.append(
            {
                "id": mid,
                "title": title,
                "tmdbId": tmdb,
                "hasFile": True,
                "path": str(mdir),
                "sizeOnDisk": 500,
                "tags": tags or [],
                "added": "2020-01-01T00:00:00Z",
                "movieFile": {"path": str(mfile), "dateAdded": date_added},
            }
        )
        self.world.radarr_history[mid] = (
            [{"eventType": "downloadFolderImported", "date": date_added}] if date_added else []
        )
        return mfile

    def _settings(self, **overrides: object) -> SyncSettings:
        base: dict[str, object] = {
            "data_dir": str(self.data),
            "media_dir": str(self.media),
            "state_file": str(self.data / "state.json"),
            "require_separate_device": False,
            "jellyfin_url": self.urls["jellyfin"],
            "jellyfin_key": self.world.jf_key,
            "radarr_url": self.urls["radarr"],
            "radarr_key": self.world.arr_key,
            "sonarr_url": self.urls["sonarr"],
            "sonarr_key": self.world.arr_key,
            "sabnzbd_url": self.urls["sabnzbd"],
            "sabnzbd_key": self.world.sab_key,
            "maintainerr_url": self.urls["maintainerr"],
            "retention_min_days": 60,
            "inactive_watch_days": 60,
            "storage_stage1_trigger_pct": 80.0,
            "storage_stage2_trigger_pct": 90.0,
            "storage_stage3_trigger_pct": 95.0,
            "storage_stage3_target_pct": 92.0,
        }
        base.update(overrides)
        return SyncSettings(**base)

    def test_maintainerr_3340_client_and_guard_exact_contract(self) -> None:
        mc = MaintainerrClient(self.urls["maintainerr"])

        # Param-less rule_exclusions fails closed (never accepts [] from 3.34.0)
        self.assertIsNone(mc.rule_exclusions())
        self.assertEqual(self.world.paramless_excl_hits, 0)

        # Legacy payloads & invalid IDs rejected before hitting HTTP
        self.assertFalse(mc.add_exclusion({"tmdbId": 101, "type": 1, "collectionId": None}))
        self.assertFalse(mc.add_exclusion({"mediaId": ""}))
        self.assertFalse(mc.add_exclusion({"mediaId": True}))
        self.assertFalse(mc.add_exclusion({"mediaId": "jf-1", "collectionId": 0}))
        self.assertFalse(mc.remove_from_collection(0, "jf-1"))
        self.assertFalse(mc.remove_from_collection(True, "jf-1"))
        self.assertFalse(mc.remove_from_collection(5, "  "))

        # HTTP 201 with code: 0 MUST return False (fail-closed!)
        self.world.maint_exclude_fail_ids.add("jf-bad")
        self.assertFalse(mc.add_exclusion({"mediaId": "jf-bad", "action": 0}))

        # HTTP 409 lock busy MUST return False
        self.world.maint_lock_busy = True
        self.assertFalse(mc.add_exclusion({"mediaId": "jf-lock", "action": 0}))
        self.world.maint_lock_busy = False

        # Valid POST /api/rules/exclusion returns True & GET via exclusions() deduplicates across 2 rule groups
        self.assertTrue(mc.add_exclusion({"mediaId": "jf-pre", "action": 0}))
        excl = mc.exclusions()
        self.assertIsInstance(excl, list)
        self.assertEqual(len(excl or []), 1)
        self.assertEqual(excl[0]["mediaServerId"], "jf-pre")

        # Valid POST /api/collections/remove handles empty 201 void response
        self.assertTrue(mc.remove_from_collection(7, "jf-col-1"))
        self.assertEqual(
            self.world.maint_removed[0],
            {"collectionId": 7, "media": [{"mediaServerId": "jf-col-1"}]},
        )

        # Malformed/boolean code in 201 fails closed
        fake_http = mock.Mock()
        fake_http.request.side_effect = [
            (201, {"code": True}, None),
            (201, {}, None),
            (201, {"code": 0, "result": "Failed"}, None),
        ]
        mc_bad = MaintainerrClient("http://m.invalid:6246", http=fake_http)
        self.assertFalse(mc_bad.add_exclusion({"mediaId": "x"}))
        self.assertFalse(mc_bad.add_exclusion({"mediaId": "x"}))
        self.assertFalse(mc_bad.add_exclusion({"mediaId": "x"}))

        # Full run_maintainerr_guard_task against Maintainerr 3.34.0 mock
        self._mk_movie(1, "Keep Film", 101, date_added="2025-01-01T00:00:00Z", tags=[1])
        self._mk_movie(2, "Unresolved Film", 202, date_added="2025-01-01T00:00:00Z", tags=[1])
        self._mk_movie(3, "Young Film", 303, date_added="2026-05-20T00:00:00Z")
        self.world.jf_catalog = [
            {"Id": "jf-101", "Type": "Movie", "Name": "Keep Film", "ProviderIds": {"Tmdb": "101"}},
            {"Id": "jf-303", "Type": "Movie", "Name": "Young Film", "ProviderIds": {"Tmdb": "303"}},
        ]
        self.world.maint_collections = [{"id": 7, "isActive": True, "arrAction": 0, "type": "movie"}]
        self.world.maint_col_media = {
            7: [{"mediaServerId": "jf-303", "tmdbId": 303, "mediaData": {"type": "movie", "title": "Young Film"}}]
        }

        from toolkit.sync_clients import ArrApiClient, JellyfinApiClient

        now = datetime.datetime(2026, 6, 1, tzinfo=UTC)
        r1 = run_maintainerr_guard_task(
            maintainerr=mc,
            radarr=ArrApiClient(self.urls["radarr"], self.world.arr_key, service="radarr"),
            sonarr=ArrApiClient(self.urls["sonarr"], self.world.arr_key, service="sonarr"),
            jellyfin=JellyfinApiClient(self.urls["jellyfin"], self.world.jf_key),
            protected_tags=frozenset({"keep"}),
            apply_actions=True,
            min_age_days=53,
            now=now,
        )
        self.assertTrue(r1["ok"])
        self.assertEqual({p["mediaId"] for p in self.world.maint_exclude_posts}, {"jf-pre", "jf-101", "jf-303"})
        self.assertEqual(len(r1["skipped_unresolved"]), 1)
        self.assertEqual(r1["skipped_unresolved"][0]["title"], "Unresolved Film")
        self.assertEqual(len(self.world.maint_removed), 2)  # initial direct check + collection removal of jf-303

        # 2nd run is idempotent: 0 duplicate exclusion POSTs!
        prev_posts = len(self.world.maint_exclude_posts)
        r2 = run_maintainerr_guard_task(
            maintainerr=mc,
            radarr=ArrApiClient(self.urls["radarr"], self.world.arr_key, service="radarr"),
            sonarr=ArrApiClient(self.urls["sonarr"], self.world.arr_key, service="sonarr"),
            jellyfin=JellyfinApiClient(self.urls["jellyfin"], self.world.jf_key),
            protected_tags=frozenset({"keep"}),
            apply_actions=True,
            min_age_days=53,
            now=now,
        )
        self.assertTrue(r2["ok"])
        self.assertEqual(len(self.world.maint_exclude_posts), prev_posts)
        # ZERO hits to removed legacy /api/exclusions 404 route!
        self.assertEqual(self.world.legacy_404_hits, [])

    def test_runtime_legacy_retention_disabled_across_all_flag_combinations_at_97pct(self) -> None:
        old_dt = "2020-01-01T00:00:00Z"
        disp_file = self._mk_movie(10, "Disposable Old", 901, date_added=old_dt)
        self.world.jf_catalog = [{"Id": "jf-901", "Type": "Movie", "Name": "Disposable Old", "ProviderIds": {"Tmdb": "901"}}]

        # Exact VM repro + dry-run + unconfirmed + missing retention_delete_enabled
        combos = [
            ("vm_repro_legacy_only", False, True, False, False, True),
            ("dry_run_all_flags", True, True, True, True, False),
            ("unconfirmed_auto", False, True, True, False, True),
            ("missing_delete_flag", False, False, True, True, True),
        ]
        for label, dry_run, ret_del, en_auto, conf, cli_apply in combos:
            with self.subTest(label=label):
                s = self._settings(
                    dry_run=dry_run,
                    retention_delete_enabled=ret_del,
                    enable_auto_retention=en_auto,
                    auto_retention_confirm_irreversible=conf,
                )
                rt = media_sync.MediaSyncRuntime(s, apply=cli_apply)
                with mock.patch("media_sync._disk_usage", return_value=(1000, 970)):
                    cyc = rt.run_cycle(force_all=True, now_epoch=1_800_000_000.0)
                self.assertTrue(cyc["retention"]["dry_run"])
                self.assertEqual(cyc["retention"]["applied_deletions"], [])
                self.assertEqual(self.world.radarr_deletes, [])
                self.assertTrue(disp_file.exists())
                self.assertEqual(self.world.sab_pauses, 0)
                self.assertEqual(rt._auto_retention_journal, [])
                self.assertEqual(self.world.legacy_404_hits, [])

    def test_runtime_protections_partial_outage_and_single_explicit_delete_with_journal(self) -> None:
        old_dt = "2020-01-01T00:00:00Z"
        f_keep = self._mk_movie(1, "Keep Tagged", 101, date_added=old_dt, tags=[1])
        f_fav = self._mk_movie(2, "User Fav", 102, date_added=old_dt)
        f_stream = self._mk_movie(3, "Now Playing", 103, date_added=old_dt)
        f_excl = self._mk_movie(4, "Maint Excluded", 104, date_added=old_dt)
        f_nodate = self._mk_movie(5, "No Import Date", 105, date_added="")
        f_disp = self._mk_movie(10, "Disposable Synth", 110, date_added=old_dt)

        self.world.jf_catalog = [
            {"Id": "jf-101", "Type": "Movie", "Name": "Keep Tagged", "ProviderIds": {"Tmdb": "101"}},
            {"Id": "jf-102", "Type": "Movie", "Name": "User Fav", "ProviderIds": {"Tmdb": "102"}},
            {"Id": "jf-103", "Type": "Movie", "Name": "Now Playing", "ProviderIds": {"Tmdb": "103"}},
            {"Id": "jf-104", "Type": "Movie", "Name": "Maint Excluded", "ProviderIds": {"Tmdb": "104"}},
            {"Id": "jf-105", "Type": "Movie", "Name": "No Import Date", "ProviderIds": {"Tmdb": "105"}},
            {"Id": "jf-110", "Type": "Movie", "Name": "Disposable Synth", "ProviderIds": {"Tmdb": "110"}},
        ]
        self.world.jf_watch_items["u2"] = [
            {"Id": "jf-102", "Type": "Movie", "ProviderIds": {"Tmdb": "102"}, "UserData": {"IsFavorite": True}}
        ]
        self.world.jf_sessions = [{"NowPlayingItem": {"Id": "jf-103", "ProviderIds": {"Tmdb": "103"}}}]
        self.world.maint_exclusions = [{"id": 1, "mediaServerId": "jf-104", "ruleGroupId": None}]

        s_full = self._settings(
            dry_run=False,
            retention_delete_enabled=True,
            enable_auto_retention=True,
            auto_retention_confirm_irreversible=True,
            auto_retention_max_per_cycle=1,
            enable_sab_queue_control=True,
        )

        # 1) Partial outages at 97% with ALL flags ON -> 0 deletes, 0 SAB pauses!
        for fail_mode in ("maint_500", "jf_users_500", "jf_sessions_500"):
            self.world.maint_fail_code = 500 if fail_mode == "maint_500" else None
            self.world.jf_users_fail = fail_mode == "jf_users_500"
            self.world.jf_sessions_fail = fail_mode == "jf_sessions_500"
            rt_po = media_sync.MediaSyncRuntime(s_full, apply=True)
            with mock.patch("media_sync._disk_usage", return_value=(1000, 970)):
                cyc_po = rt_po.run_cycle(force_all=True, now_epoch=1_800_000_000.0)
            self.assertTrue(cyc_po["tasks"]["auto_retention"]["blocked"], fail_mode)
            self.assertEqual(self.world.radarr_deletes, [])
            self.assertEqual(self.world.sab_pauses, 0)
        self.world.maint_fail_code = None
        self.world.jf_users_fail = False
        self.world.jf_sessions_fail = False

        # 2) Explicit opt-in with Maintainerr 3.34.0 active: ONLY disposable movie 10 deleted & journaled!
        rt = media_sync.MediaSyncRuntime(s_full, apply=True)
        with mock.patch("media_sync._disk_usage", return_value=(1000, 970)):
            cyc = rt.run_cycle(force_all=True, now_epoch=1_800_000_010.0)
        self.assertTrue(cyc["retention"]["dry_run"])
        self.assertEqual(cyc["retention"]["applied_deletions"], [])
        self.assertEqual([d[0] for d in self.world.radarr_deletes], [10])
        self.assertFalse(f_disp.exists())
        for pf in (f_keep, f_fav, f_stream, f_excl, f_nodate):
            self.assertTrue(pf.exists())
        self.assertEqual(len(rt._auto_retention_journal), 1)
        self.assertEqual(rt._auto_retention_journal[0]["status"], "deleted")
        self.assertEqual(rt._auto_retention_journal[0]["scope"], "permanent_arr_delete")
        self.assertEqual(self.world.legacy_404_hits, [])

        # 3) Next cycle at 97% with ONLY protected items remaining -> 0 deletes, Stage-3 Guardian pauses SAB,
        #    and independent sab_queue_control does NOT resume the Guardian-paused queue!
        with mock.patch("media_sync._disk_usage", return_value=(1000, 970)):
            cyc2 = rt.run_cycle(force_all=True, now_epoch=1_800_000_020.0)
        self.assertEqual([d[0] for d in self.world.radarr_deletes], [10])
        self.assertTrue(cyc2["tasks"]["auto_retention"]["pause_downloader"])
        self.assertTrue(rt._guardian_state["sab_paused_by_guardian"])
        self.assertEqual(self.world.sab_pauses, 1)
        self.assertEqual(self.world.sab_resumes, 0)

        # 4) Recovery below Stage-3 target (60%) resumes SAB cleanly & performs 0 extra deletes!
        with mock.patch("media_sync._disk_usage", return_value=(1000, 600)):
            cyc3 = rt.run_cycle(force_all=True, now_epoch=1_800_000_030.0)
        self.assertTrue(cyc3["tasks"]["auto_retention"]["resumed_downloader"])
        self.assertFalse(rt._guardian_state["sab_paused_by_guardian"])
        self.assertEqual(self.world.sab_resumes, 1)
        self.assertEqual(self.world.legacy_404_hits, [])

    def test_auto_retention_per_candidate_jit_probe_aborts_second_delete(self) -> None:
        old_dt = "2020-01-01T00:00:00Z"
        self._mk_movie(21, "Synth One", 210, date_added=old_dt)
        self._mk_movie(22, "Synth Two", 220, date_added=old_dt)
        self.world.jf_catalog = [
            {"Id": "jf-210", "Type": "Movie", "Name": "Synth One", "ProviderIds": {"Tmdb": "210"}},
            {"Id": "jf-220", "Type": "Movie", "Name": "Synth Two", "ProviderIds": {"Tmdb": "220"}},
        ]

        class _FailSecondJitGuard:
            def __init__(self) -> None:
                self.j_calls = 0

            def verify_integrity(self):
                return True, []

            def jit_write_probe(self):
                # 1st call: pre-loop OK, 2nd call: before item 1 OK, 3rd call: before item 2 FAIL
                self.j_calls += 1
                return (self.j_calls <= 2, [] if self.j_calls <= 2 else ["ro fs"])

        from toolkit.sync_clients import ArrApiClient, DownloaderClient, JellyfinApiClient, RequestClient

        guard = _FailSecondJitGuard()
        s = self._settings(
            dry_run=False,
            retention_delete_enabled=True,
            enable_auto_retention=True,
            auto_retention_confirm_irreversible=True,
            auto_retention_max_per_cycle=2,
        )
        res = run_auto_retention_task(
            radarr=ArrApiClient(self.urls["radarr"], self.world.arr_key, service="radarr"),
            sonarr=ArrApiClient(self.urls["sonarr"], self.world.arr_key, service="sonarr"),
            jellyfin=JellyfinApiClient(self.urls["jellyfin"], self.world.jf_key),
            maintainerr=MaintainerrClient(self.urls["maintainerr"]),
            seerr=RequestClient("", ""),
            sab=DownloaderClient(self.urls["sabnzbd"], self.world.sab_key),
            guard=guard,
            settings=s,
            seerr_requests=[],
            total_bytes=1000,
            used_bytes=970,
            active_terms=set(),
            guardian_state={},
            apply_actions=True,
            now_dt=datetime.datetime(2026, 6, 1, tzinfo=UTC),
            now_ts=1_800_000_000.0,
        )
        self.assertTrue(res["blocked"])
        self.assertEqual(res["reason"], "jit_guard_failed_before_delete")
        self.assertEqual(len(self.world.radarr_deletes), 1)
        self.assertEqual(guard.j_calls, 3)

    def test_maintainerr_zero_rule_groups_global_exclusions_and_no_n_plus_one(self) -> None:
        from toolkit.sync_clients import ArrApiClient, JellyfinApiClient

        old_dt = "2020-01-01T00:00:00Z"
        young_dt = "2026-05-25T00:00:00Z"
        f_excl = self._mk_movie(10, "Global Excluded", 104, date_added=old_dt)
        f_disp = self._mk_movie(11, "Disposable Ok", 110, date_added=old_dt)
        self._mk_movie(12, "Keep Tagged", 202, date_added=old_dt, tags=[1])
        self._mk_movie(13, "Too Young", 303, date_added=young_dt)

        self.world.jf_catalog = [
            {"Id": "jf-104", "Type": "Movie", "Name": "Global Excluded", "ProviderIds": {"Tmdb": "104"}},
            {"Id": "jf-110", "Type": "Movie", "Name": "Disposable Ok", "ProviderIds": {"Tmdb": "110"}},
            {"Id": "jf-202", "Type": "Movie", "Name": "Keep Tagged", "ProviderIds": {"Tmdb": "202"}},
            {"Id": "jf-303", "Type": "Movie", "Name": "Too Young", "ProviderIds": {"Tmdb": "303"}},
        ]
        # 0 rule groups + existing global exclusions (NO watch history, NO keep tag on movie 10!)
        self.world.maint_rule_groups = []
        self.world.maint_exclusions = [
            {"id": 9, "mediaServerId": "jf-104", "ruleGroupId": None},
            {"id": 10, "mediaServerId": "jf-202", "ruleGroupId": None},
        ]
        mc = MaintainerrClient(self.urls["maintainerr"])

        # 1) Direct client contract: 0 groups + no IDs fails closed (None), NOT []!
        self.assertIsNone(mc.exclusions())
        self.assertEqual(self.world.paramless_excl_hits, 0)
        self.assertEqual(mc.exclusions(media_server_ids=[]), [])
        got = mc.exclusions(media_server_ids=["jf-104", "jf-104", "jf-110"])
        self.assertEqual(len(got or []), 1)
        self.assertEqual(got[0]["mediaServerId"], "jf-104")
        self.assertEqual(self.world.ms_excl_queries, ["jf-104", "jf-110"])

        # 2) Client error response on ?mediaServerId=... fails closed (None)
        self.world.ms_excl_fail_ids.add("jf-104")
        self.assertIsNone(mc.exclusions(media_server_ids=["jf-104"]))
        self.world.ms_excl_fail_ids.clear()

        # 3) Maintainerr Guard with 0 rule groups: skips already-excluded jf-202, adds jf-303 (young), 2nd run = 0 POSTs!
        self.world.ms_excl_queries.clear()
        jf_cli = JellyfinApiClient(self.urls["jellyfin"], self.world.jf_key)
        rad_cli = ArrApiClient(self.urls["radarr"], self.world.arr_key, service="radarr")
        son_cli = ArrApiClient(self.urls["sonarr"], self.world.arr_key, service="sonarr")
        now_dt = datetime.datetime(2026, 6, 1, tzinfo=UTC)
        g1 = run_maintainerr_guard_task(
            maintainerr=mc, radarr=rad_cli, sonarr=son_cli, jellyfin=jf_cli,
            protected_tags=frozenset({"keep"}), apply_actions=True, min_age_days=53, now=now_dt,
        )
        self.assertTrue(g1["ok"])
        self.assertEqual([p["mediaId"] for p in self.world.maint_exclude_posts], ["jf-303"])
        self.assertEqual(set(self.world.ms_excl_queries), {"jf-202", "jf-303"})  # skipped jf-104/jf-110 (no N+1!)

        prev_posts = len(self.world.maint_exclude_posts)
        g2 = run_maintainerr_guard_task(
            maintainerr=mc, radarr=rad_cli, sonarr=son_cli, jellyfin=jf_cli,
            protected_tags=frozenset({"keep"}), apply_actions=True, min_age_days=53, now=now_dt,
        )
        self.assertTrue(g2["ok"])
        self.assertEqual(len(self.world.maint_exclude_posts), prev_posts)

        # Error on ?mediaServerId fails closed (ok=False, 0 POSTs)
        self.world.maint_exclusions = [e for e in self.world.maint_exclusions if e["mediaServerId"] != "jf-303"]
        self.world.ms_excl_fail_ids.add("jf-303")
        g_err = run_maintainerr_guard_task(
            maintainerr=mc, radarr=rad_cli, sonarr=son_cli, jellyfin=jf_cli,
            protected_tags=frozenset({"keep"}), apply_actions=True, min_age_days=53, now=now_dt,
        )
        self.assertFalse(g_err["ok"])
        self.assertEqual(len(self.world.maint_exclude_posts), prev_posts)
        self.world.ms_excl_fail_ids.clear()
        # Restore jf-303 global exclusion so Stage-3 test verifies ONLY jf-110 is eligible
        self.world.maint_exclusions.append({"id": 11, "mediaServerId": "jf-303", "ruleGroupId": None})

        # 4) MediaSyncRuntime at 97% disk with 0 rule groups: error fails closed (0 deletes),
        #    normal case protects jf-104 (even with zero watch history/tags!) and deletes ONLY jf-110;
        #    unresolved Jellyfin ID fails closed (0 deletes)!
        s_full = self._settings(
            dry_run=False, retention_delete_enabled=True, enable_auto_retention=True,
            auto_retention_confirm_irreversible=True, auto_retention_max_per_cycle=1,
            storage_stage3_trigger_pct=95.0,
        )
        self.world.ms_excl_fail_ids.add("jf-104")
        rt_err = media_sync.MediaSyncRuntime(s_full, apply=True)
        with mock.patch("media_sync._disk_usage", return_value=(1000, 970)):
            c_err = rt_err.run_cycle(force_all=True, now_epoch=1_800_000_000.0)
        self.assertTrue(c_err["tasks"]["auto_retention"]["blocked"])
        self.assertEqual(self.world.radarr_deletes, [])
        self.assertEqual(self.world.sab_pauses, 0)
        self.world.ms_excl_fail_ids.clear()

        # Remove movie 10's Jellyfin catalog entry -> unresolved ID MUST fail closed (0 deletes of 10!)
        saved_cat = list(self.world.jf_catalog)
        self.world.jf_catalog = [x for x in saved_cat if x["Id"] != "jf-104"]
        rt_unres = media_sync.MediaSyncRuntime(s_full, apply=True)
        with mock.patch("media_sync._disk_usage", return_value=(1000, 970)):
            c_unres = rt_unres.run_cycle(force_all=True, now_epoch=1_800_000_010.0)
        self.assertTrue(f_excl.exists())
        self.assertNotIn(10, [d[0] for d in self.world.radarr_deletes])
        self.assertGreaterEqual(c_unres["tasks"]["auto_retention"]["stats"]["maintainerr_id_unresolved"], 1)
        # Restore catalog and verify disposable movie 11 was deleted only once (not 10!), journaled!
        self.assertEqual([d[0] for d in self.world.radarr_deletes], [11])
        self.assertFalse(f_disp.exists())
        self.assertEqual(len(rt_unres._auto_retention_journal), 1)
        self.assertEqual(rt_unres._auto_retention_journal[0]["status"], "deleted")

        # Restore catalog & verify movie 10 (globally excluded via jf-104) stays PROTECTED at 97% (Stage-3 pauses SAB!)
        self.world.jf_catalog = saved_cat
        self.world.ms_excl_queries.clear()
        rt_prot = media_sync.MediaSyncRuntime(s_full, apply=True)
        with mock.patch("media_sync._disk_usage", return_value=(1000, 970)):
            c_prot = rt_prot.run_cycle(force_all=True, now_epoch=1_800_000_020.0)
        self.assertTrue(f_excl.exists())
        self.assertEqual([d[0] for d in self.world.radarr_deletes], [11])
        self.assertEqual(c_prot["tasks"]["auto_retention"]["stats"]["maintainerr_excluded"], 2)
        self.assertTrue(c_prot["tasks"]["auto_retention"]["pause_downloader"])
        # Legacy planner at 97% also sees jf-104 global exclusion -> 0 eligible candidates (keep/young/excl all protected)
        self.assertTrue(c_prot["retention"]["dry_run"])
        self.assertEqual(c_prot["retention"]["candidate_count"], 0)
        self.assertEqual(self.world.paramless_excl_hits, 0)
        self.assertEqual(self.world.legacy_404_hits, [])

        # 5) Normal rule-group mode uses ?rulegroupId=<id> with ZERO ?mediaServerId=<id> N+1 queries!
        self.world.maint_rule_groups = [{"id": 1, "isActive": True}]
        self.world.ms_excl_queries.clear()
        excl_rg = mc.exclusions()
        self.assertIsInstance(excl_rg, list)
        self.assertEqual(self.world.ms_excl_queries, [])

    def test_maintainerr_excluded_stat_normal_rule_group_movie_and_series_no_double_count(self) -> None:
        old_dt = "2020-01-01T00:00:00Z"
        f_global = self._mk_movie(31, "Global Excl", 310, date_added=old_dt)
        f_group = self._mk_movie(32, "Group Excl", 320, date_added=old_dt)
        f_overlap = self._mk_movie(33, "Overlap Excl Keep", 330, date_added=old_dt, tags=[1])
        f_ctrl = self._mk_movie(34, "Control Disposable", 340, date_added=old_dt)

        sdir = self.media / "tv" / "ExcludedShow"
        sdir.mkdir(parents=True, exist_ok=True)
        self.world.sonarr_series = [
            {"id": 41, "title": "ExcludedShow", "tvdbId": 4100, "path": str(sdir), "tags": [], "seasons": [{"seasonNumber": 1, "monitored": True}]}
        ]
        self.world.jf_catalog = [
            {"Id": "jf-310", "Type": "Movie", "Name": "Global Excl", "ProviderIds": {"Tmdb": "310"}},
            {"Id": "jf-320", "Type": "Movie", "Name": "Group Excl", "ProviderIds": {"Tmdb": "320"}},
            {"Id": "jf-330", "Type": "Movie", "Name": "Overlap Excl Keep", "ProviderIds": {"Tmdb": "330"}},
            {"Id": "jf-340", "Type": "Movie", "Name": "Control Disposable", "ProviderIds": {"Tmdb": "340"}},
            {"Id": "jf-4100", "Type": "Series", "Name": "ExcludedShow", "ProviderIds": {"Tvdb": "4100"}},
        ]
        self.world.maint_rule_groups = [{"id": 1, "isActive": True}]
        self.world.maint_exclusions = [
            {"id": 1, "mediaServerId": "jf-310", "ruleGroupId": None},
            {"id": 2, "mediaServerId": "jf-320", "ruleGroupId": 1},
            {"id": 3, "mediaServerId": "jf-330", "ruleGroupId": None},
            {"id": 4, "mediaServerId": "jf-4100", "ruleGroupId": 1},
        ]
        s_full = self._settings(
            dry_run=False, retention_delete_enabled=True, enable_auto_retention=True,
            auto_retention_confirm_irreversible=True, auto_retention_max_per_cycle=1,
            storage_stage3_trigger_pct=95.0,
        )
        rt = media_sync.MediaSyncRuntime(s_full, apply=True)
        with mock.patch("media_sync._disk_usage", return_value=(1000, 970)):
            cyc = rt.run_cycle(force_all=True, now_epoch=1_800_000_000.0)
        ar = cyc["tasks"]["auto_retention"]
        self.assertTrue(ar["ok"])
        self.assertEqual([d[0] for d in self.world.radarr_deletes], [34])
        self.assertFalse(f_ctrl.exists())
        for pf in (f_global, f_group, f_overlap):
            self.assertTrue(pf.exists())
        # First-match-wins: 3 movies (global, group, overlap w/ keep) + 1 series = 4, zero double-counting!
        self.assertEqual(ar["stats"]["maintainerr_excluded"], 4)
        self.assertEqual(ar["stats"]["favorites"], 0)
        self.assertEqual(self.world.ms_excl_queries, [])
        self.assertEqual(self.world.legacy_404_hits, [])




if __name__ == "__main__":
    unittest.main()
