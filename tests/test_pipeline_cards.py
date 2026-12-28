"""Behavioral acceptance tests for full-parity pipeline Discord live cards.

Uses strictly synthetic fixtures and in-process local loopback HTTP servers
(zero external Discord, Seerr, *arr, or Jellyfin requests).
"""

from __future__ import annotations

import datetime
from io import BytesIO
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
if str(REPO_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tests"))

from test_live_cards import _MockDiscordState, _start_mock_discord  # noqa: E402
from toolkit.media_check import UTC  # noqa: E402
from toolkit.media_server_checks import media_playable  # noqa: E402
from toolkit.sync_banners import banners_available  # noqa: E402
from toolkit.sync_clients import ArrApiClient, JellyfinApiClient, RequestClient  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_live_cards import DiscordLiveTransport, LiveCardManager, static_banner_alt  # noqa: E402
from toolkit.sync_pipeline_cards import (  # noqa: E402
    PipelineCardManager,
    PipelineSabSnapshot,
    group_episode_rows,
    render_pipeline_tv_card,
    resolve_movie_inactive_outcome,
)


def _tiny_png_bytes(color: tuple[int, int, int] = (40, 90, 140), size: tuple[int, int] = (64, 96)) -> bytes:
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _playable_item(item_id: str = "jf-1", *, name: str = "Example Film", tmdb: str = "101",
                   tvdb: str = "", season: int = 1, ep: int = 1, codec: str = "h264") -> dict:
    pids: dict[str, str] = {}
    if tmdb:
        pids["Tmdb"] = tmdb
    if tvdb:
        pids["Tvdb"] = tvdb
    return {
        "Id": item_id,
        "Name": name,
        "LocationType": "FileSystem",
        "RunTimeTicks": 3_600_000_000,
        "ProviderIds": pids,
        "ParentIndexNumber": season,
        "IndexNumber": ep,
        "MediaSources": [
            {
                "Size": 500 * 1024 * 1024,
                "MediaStreams": [{"Type": "Video", "Codec": codec, "Width": 1920, "Height": 1080}],
            }
        ],
    }


class _FakeSonarr:
    def __init__(self, series_list=None, episodes_by_id=None, ep_files_by_id=None, history_by_id=None) -> None:
        self.configured = True
        self._series = series_list
        self._eps = episodes_by_id or {}
        self._files = ep_files_by_id or {}
        self._hist = history_by_id or {}

    def library(self, endpoint: str):
        return self._series

    def episodes(self, series_id: int):
        return self._eps.get(series_id)

    def episode_files(self, series_id: int):
        return self._files.get(series_id, [])

    def history_series(self, series_id: int, *, page_size: int = 15):
        return self._hist.get(series_id)


class _FakeRadarr:
    def __init__(self, movies=None, history_by_id=None, failed_by_id=None) -> None:
        self.configured = True
        self._movies = movies
        self._hist = history_by_id or {}
        self._failed = failed_by_id or {}

    def library(self, endpoint: str):
        return self._movies

    def movie_history(self, movie_id: int, *, timeout: float = 8.0):
        return self._hist.get(movie_id)

    def failed_history_movie(self, movie_id: int, *, timeout: float = 8.0):
        return self._failed.get(movie_id, [])


class _FakeJellyfin:
    def __init__(self, series_items=None, movie_items=None, eps_by_series=None) -> None:
        self.configured = True
        self.series_items = series_items
        self.movie_items = movie_items
        self.eps_by_series = eps_by_series or {}
        self.refresh_calls: list[tuple[object, float]] = []

    def search_items(self, item_type: str, search_term: str = "", *, timeout: float = 6.0):
        if item_type == "Series":
            return self.series_items
        return self.movie_items

    def episodes_of_series(self, series_id, *, timeout: float = 8.0):
        return self.eps_by_series.get(str(series_id))

    def trigger_refresh(self, item_id=None, *, throttle_sec: float = 0.0, timeout: float = 8.0) -> bool:
        self.refresh_calls.append((item_id, throttle_sec))
        return True


class _FakeSeerr:
    def __init__(self, mapping=None) -> None:
        self.configured = True
        self.mapping = mapping or {}
        self.calls = 0

    def requester_and_status(self, title=None, *, tmdb_id=None, tvdb_id=None):
        self.calls += 1
        key = str(tmdb_id or tvdb_id or title or "")
        return self.mapping.get(key, {"name": None, "status": None, "media_status": None, "approved": None})


class TestPipelineConfigAndClients(unittest.TestCase):
    def test_config_defaults_and_validation(self) -> None:
        s = SyncSettings()
        self.assertEqual(s.live_cards_mode, "simple")
        self.assertFalse(s.live_cards_show_requester)
        self.assertFalse(s.live_cards_show_storage)
        self.assertEqual(s.live_cards_public_url, "")
        self.assertEqual(s.validate(), [])

        bad_mode = SyncSettings(live_cards_mode="invalid")
        self.assertTrue(any("MEDIA_SYNC_LIVE_CARDS_MODE" in e for e in bad_mode.validate()))

        bad_url = SyncSettings(live_cards_public_url="http://media.example.invalid")
        self.assertTrue(any("MEDIA_SYNC_LIVE_CARDS_PUBLIC_URL" in e for e in bad_url.validate()))

        cred_url = SyncSettings(live_cards_public_url="https://user:pass@media.example.invalid")
        self.assertTrue(any("MEDIA_SYNC_LIVE_CARDS_PUBLIC_URL" in e for e in cred_url.validate()))

        ok_url = SyncSettings(live_cards_mode="pipeline", live_cards_public_url="https://media.example.invalid")
        self.assertEqual(ok_url.validate(), [])

    def test_media_playable_require_codec_flag(self) -> None:
        no_codec = _playable_item(codec="")
        self.assertTrue(media_playable(no_codec))
        self.assertFalse(media_playable(no_codec, require_codec=True))
        with_codec = _playable_item(codec="hevc")
        self.assertTrue(media_playable(with_codec, require_codec=True))

    def test_arr_queue_include_details_params(self) -> None:
        captured: list[str] = []

        class _FakeHttp:
            def request(self, method, url, **_kw):
                captured.append(url)
                return 200, {"records": []}, None

        sonarr = ArrApiClient("http://127.0.0.1:8989", "k", service="sonarr", http=_FakeHttp())
        radarr = ArrApiClient("http://127.0.0.1:7878", "k", service="radarr", http=_FakeHttp())
        sonarr.queue(include_details=True)
        radarr.queue(include_details=True)
        self.assertIn("includeSeries=true", captured[0])
        self.assertIn("includeEpisode=true", captured[0])
        self.assertIn("includeMovie=true", captured[1])

    def test_jellyfin_trigger_refresh_item_and_throttle(self) -> None:
        urls: list[str] = []

        class _FakeHttp:
            def request(self, method, url, **_kw):
                urls.append(f"{method} {url}")
                return 204, None, None

        jf = JellyfinApiClient("http://127.0.0.1:8096", "k", http=_FakeHttp())
        self.assertTrue(jf.trigger_refresh(item_id="abc-1", throttle_sec=300.0))
        self.assertFalse(jf.trigger_refresh(item_id="abc-1", throttle_sec=300.0))
        self.assertEqual(len(urls), 1)
        self.assertIn("/Items/abc-1/Refresh", urls[0])

    def test_seerr_all_requests_cached_and_status_honesty(self) -> None:
        calls: list[str] = []
        pages = {
            "0": {
                "pageInfo": {"results": 3},
                "results": [
                    {"id": 1, "status": 1, "media": {"tmdbId": 500, "status": 2}, "requestedBy": {"displayName": "Alex"}},
                    {"id": 2, "status": 2, "media": {"tvdbId": 700, "status": 3}, "requestedBy": {"username": "Sam"}},
                ],
            },
            "2": {
                "pageInfo": {"results": 3},
                "results": [
                    {"id": 3, "status": 3, "media": {"tmdbId": 900, "status": 1}, "requestedBy": {}},
                ],
            },
        }

        class _FakeHttp:
            def request(self, method, url, **_kw):
                calls.append(url)
                skip = url.split("skip=")[1].split("&")[0] if "skip=" in url else "0"
                return 200, pages.get(skip, {"results": []}), None

        cli = RequestClient("http://127.0.0.1:5055", "k", http=_FakeHttp())
        res1 = cli.all_requests_cached(page_size=2, max_pages=5)
        res2 = cli.all_requests_cached(page_size=2, max_pages=5)
        self.assertEqual(len(res1), 3)
        self.assertEqual(len(res2), 3)
        self.assertEqual(len(calls), 2)

        pending = cli.requester_and_status(tmdb_id=500)
        self.assertEqual(pending["name"], "Alex")
        self.assertEqual(pending["status"], 1)
        self.assertFalse(pending["approved"])

        approved = cli.requester_and_status(tvdb_id=700)
        self.assertEqual(approved["name"], "Sam")
        self.assertEqual(approved["status"], 2)
        self.assertTrue(approved["approved"])

        declined_no_name = cli.requester_and_status(tmdb_id=900)
        self.assertIsNone(declined_no_name["name"])
        self.assertEqual(declined_no_name["status"], 3)
        self.assertFalse(declined_no_name["approved"])

        cli.invalidate_requests_cache()
        cli.all_requests_cached(page_size=2, max_pages=5)
        self.assertEqual(len(calls), 4)


class TestStaticAltTextAndLiveLifecycle(unittest.TestCase):
    def test_static_banner_alt_never_contains_dynamic_stage_or_pct(self) -> None:
        alt_de = static_banner_alt("Example Doc (2025)", "1080p / HEVC", media_type="movie", lang="de")
        alt_en = static_banner_alt("Alpine Series · Season 2", "2160p", media_type="tv", lang="en")
        self.assertEqual(alt_de, "Filmbanner: Example Doc (2025) — 1080p / HEVC")
        self.assertEqual(alt_en, "Series banner: Alpine Series · Season 2 — 2160p")
        for forbidden in ("%", "Download", "Downloading", "Import", "Completed", "Abgeschlossen"):
            self.assertNotIn(forbidden, alt_de)
            self.assertNotIn(forbidden, alt_en)

    @unittest.skipUnless(banners_available(), "Pillow not installed")
    def test_live_card_manager_keeps_static_alt_across_lifecycle(self) -> None:
        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            mgr = LiveCardManager(
                DiscordLiveTransport(url, allow_loopback_http=True),
                min_edit_sec=10.0,
                lang="de",
                banners_enabled=True,
            )
            poster = _tiny_png_bytes()
            item = {
                "key": "sab:nzo-1",
                "title": "Sample Archive (2025)",
                "stage": "Downloading",
                "progress_pct": 30.0,
                "size_mb": 2048.0,
                "mbleft": 1433.6,
                "speed_kbs": 10240.0,
                "quality": "1080p / H.264",
                "media_type": "movie",
                "poster_bytes": poster,
            }
            mgr.sync([item], now=100.0, apply_actions=True, sab_queue_available=True)
            self.assertEqual(len(state.multipart_calls), 1)
            alt_sent = state.multipart_calls[0][2]["attachments"][0]["description"]
            self.assertEqual(alt_sent, "Filmbanner: Sample Archive (2025) — 1080p / H.264")
            self.assertNotIn("30", alt_sent)
            self.assertNotIn("Download", alt_sent)

            # Subsequent progress + completion PATCHes keep the original static attachment with ZERO re-upload.
            mgr.sync([{**item, "progress_pct": 80.0, "mbleft": 409.6}], now=120.0, apply_actions=True, sab_queue_available=True)
            mgr.sync([], now=140.0, apply_actions=True, sab_queue_available=True, arr_queues={"radarr": []})
            self.assertEqual(len(state.multipart_calls), 1)
            patch_calls = [c for c in state.calls if c[0] == "PATCH"]
            self.assertGreaterEqual(len(patch_calls), 2)
            for _, _, body in patch_calls:
                self.assertEqual(body["embeds"][0]["image"]["url"], "attachment://hero.png")
                self.assertNotIn("attachments", body)
        finally:
            srv.shutdown()
            srv.server_close()


class TestPipelineCardRenderingAndBehavior(unittest.TestCase):
    def _build_tv_fixture(self, now_dt: datetime.datetime):
        past = (now_dt - datetime.timedelta(days=5)).isoformat().replace("+00:00", "Z")
        future = (now_dt + datetime.timedelta(days=7)).isoformat().replace("+00:00", "Z")
        eps = [
            {"id": 10, "seasonNumber": 1, "episodeNumber": 1, "monitored": True, "hasFile": True, "airDateUtc": past},
            {"id": 11, "seasonNumber": 1, "episodeNumber": 2, "monitored": True, "hasFile": True, "airDateUtc": past},
            {"id": 12, "seasonNumber": 1, "episodeNumber": 3, "monitored": True, "hasFile": False, "airDateUtc": past},
            {"id": 13, "seasonNumber": 1, "episodeNumber": 4, "monitored": True, "hasFile": False, "airDateUtc": past},
            {"id": 14, "seasonNumber": 1, "episodeNumber": 5, "monitored": True, "hasFile": False, "airDateUtc": past},
            {"id": 15, "seasonNumber": 1, "episodeNumber": 6, "monitored": True, "hasFile": False, "airDateUtc": past},
            {"id": 16, "seasonNumber": 1, "episodeNumber": 7, "monitored": True, "hasFile": False, "airDateUtc": future},
            {"id": 17, "seasonNumber": 1, "episodeNumber": 8, "monitored": True, "hasFile": False, "airDateUtc": None},
        ]
        aired = [e for e in eps if e["hasFile"] or (e["airDateUtc"] and e["airDateUtc"] == past)]
        sab = PipelineSabSnapshot.from_queue(
            {
                "queue": {
                    "kbpersec": "20480",
                    "paused": False,
                    "slots": [
                        {"nzo_id": "nzo-pack", "status": "Downloading", "mb": "2000", "mbleft": "1000"},
                        {"nzo_id": "nzo-e5", "status": "Downloading", "mb": "500", "mbleft": "500"},
                    ],
                }
            }
        )
        # Season pack (same downloadId for E03 & E04) + separate E05 queued behind it
        q_recs = [
            {
                "downloadId": "nzo-pack",
                "seriesId": 1,
                "title": "Harbor.Log.S01E03E04.1080p.WEB.H264",
                "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
                "series": {"id": 1, "title": "Harbor Log", "tvdbId": 999},
                "episode": {"seasonNumber": 1, "episodeNumber": 3},
                "status": "downloading",
                "trackedDownloadState": "downloading",
                "trackedDownloadStatus": "ok",
            },
            {
                "downloadId": "nzo-pack",
                "seriesId": 1,
                "title": "Harbor.Log.S01E03E04.1080p.WEB.H264",
                "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
                "series": {"id": 1, "title": "Harbor Log", "tvdbId": 999},
                "episode": {"seasonNumber": 1, "episodeNumber": 4},
                "status": "downloading",
                "trackedDownloadState": "downloading",
                "trackedDownloadStatus": "ok",
            },
            {
                "downloadId": "nzo-e5",
                "seriesId": 1,
                "title": "Harbor.Log.S01E05.1080p.WEB.H264",
                "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
                "series": {"id": 1, "title": "Harbor Log", "tvdbId": 999},
                "episode": {"seasonNumber": 1, "episodeNumber": 5},
                "status": "queued",
                "trackedDownloadState": "downloading",
                "trackedDownloadStatus": "ok",
            },
        ]
        group = {
            "m_type": "tv",
            "id": 1,
            "title": "Harbor Log",
            "season": 1,
            "queue_records": q_recs,
            "season_eps": eps,
            "aired_eps": aired,
            "verified_nums": {1},
            "active_target_ep": 3,
            "search_resume": {6: int(now_dt.timestamp()) + 7200},
        }
        return group, sab

    def test_tv_card_season_pack_dedup_bundling_airdate_requester_storage(self) -> None:
        now_dt = datetime.datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
        group, sab = self._build_tv_fixture(now_dt)

        # Privacy defaults: NO requester, NO fabricated approval, NO storage line
        priv = render_pipeline_tv_card(
            group,
            sab,
            disk_info={"total_bytes": 1000 * 1024**3, "used_bytes": 500 * 1024**3},
            mount_ok=True,
            episode_files=[{"seasonNumber": 1, "size": 1024**3}],
            req_info={"name": "Alex", "status": 1, "approved": False},
            quality_tag="1080p / H.264",
            lang="de",
            has_banner=True,
            show_requester=False,
            show_storage=False,
            now_dt=now_dt,
        )["payload"]["embeds"][0]
        priv_blob = json.dumps(priv, ensure_ascii=False)
        self.assertNotIn("Alex", priv_blob)
        self.assertNotIn("Anfrage genehmigt", priv_blob)
        self.assertNotIn("Anfrage ausstehend", priv_blob)
        self.assertNotIn("HDD ", priv_blob)
        self.assertNotIn("Bereits auf der HDD", priv_blob)
        # Season pack dedup & counts & airDates & search paused
        self.assertIn("**1 von 6 Folgen in Jellyfin verfügbar**", priv["description"])
        self.assertIn("2 noch unveröffentlicht", priv["description"])
        self.assertIn("Folgenpaket · E03", priv["description"])
        self.assertIn("50 %", priv["description"])
        self.assertIn("▰", priv["description"])
        ep_field = next(f["value"] for f in priv["fields"] if f["name"] == "Folgen")
        self.assertIn("🟢 `E01`  In Jellyfin verfügbar", ep_field)
        self.assertIn("🟡 `E02`  Indizierung in Jellyfin", ep_field)
        self.assertIn("Wartet auf E03", ep_field)
        self.assertIn("Suche pausiert", ep_field)
        self.assertIn("<t:", ep_field)
        self.assertIn("Geplant für 04.01.2027", ep_field)
        self.assertIn("Ausstrahlung offen", ep_field)
        self.assertEqual(priv["image"]["url"], "attachment://hero.png")

        # Opt-in requester + REAL pending status (never fabricated "approved") + verified storage
        full = render_pipeline_tv_card(
            group,
            sab,
            disk_info={"total_bytes": 1000 * 1024**3, "used_bytes": 500 * 1024**3},
            mount_ok=True,
            episode_files=[{"seasonNumber": 1, "size": 1024**3}],
            req_info={"name": "Alex", "status": 1, "approved": False},
            quality_tag="1080p / H.264",
            lang="de",
            has_banner=True,
            show_requester=True,
            show_storage=True,
            now_dt=now_dt,
        )["payload"]["embeds"][0]
        self.assertIn("Anfrage ausstehend", full["description"])
        self.assertNotIn("Anfrage genehmigt", full["description"])
        req_field = next(f for f in full["fields"] if f["name"] == "Angefragt von Alex")
        # Unique downloadIds summed ONCE: nzo-pack (1000 MiB) + nzo-e5 (500 MiB) = 1500 MiB -> 1,46 GiB (NOT 2500 MiB!)
        self.assertIn("1,46 GiB übrig", req_field["value"])
        self.assertIn("Bereits auf der HDD  ·  1,00 GiB", req_field["value"])
        self.assertIn("HDD 500,0 GiB frei (50,0 % belegt)", req_field["value"])

        # Mount guard off -> storage suppressed even when show_storage=True
        nomount = render_pipeline_tv_card(
            group,
            sab,
            disk_info={"total_bytes": 1000 * 1024**3, "used_bytes": 500 * 1024**3},
            mount_ok=False,
            show_storage=True,
            lang="en",
            now_dt=now_dt,
        )["payload"]["embeds"][0]
        self.assertNotIn("HDD ", json.dumps(nomount))

    def test_episode_row_bundling_and_overflow_cap(self) -> None:
        rows = [(i, "Available in Jellyfin", "available") for i in range(1, 16)]
        bundled = group_episode_rows(rows, target=8, mark=True, lang="en")
        self.assertIn("`E01–07`", bundled)
        self.assertIn("`E08`", bundled)
        self.assertIn("`E09–15`", bundled)

        # Distinct alternating statuses exceed 10 lines -> capped with head/tail overflow counters
        many = [(i, f"Status {i}", "queued") for i in range(1, 18)]
        capped = group_episode_rows(many, target=9, mark=True, lang="en", max_lines=10)
        self.assertIn("earlier episodes", capped)
        self.assertIn("more episodes", capped)

    def test_movie_inactive_outcome_priority_and_fail_closed(self) -> None:
        now_ts = 1_798_416_000.0
        dt_fail = datetime.datetime.fromtimestamp(now_ts + 30, tz=UTC).isoformat()
        dt_old = datetime.datetime.fromtimestamp(now_ts - 600, tz=UTC).isoformat()

        card = {"id": 5, "last_download_id": "dl-abc", "download_started_at": now_ts, "last_active": now_ts}
        # Matching downloadId -> failed
        r_fail = _FakeRadarr(history_by_id={5: [
            {"id": 1, "eventType": "grabbed", "date": dt_old, "downloadId": "dl-abc"},
            {"id": 2, "eventType": "downloadFailed", "date": dt_fail, "downloadId": "dl-abc", "data": {"message": "Bad RAR"}},
        ]})
        self.assertEqual(resolve_movie_inactive_outcome(card, {"id": 5, "hasFile": False}, r_fail)[0], "failed")

        # Same timestamp tie: imported (3) beats grabbed (2) beats downloadFailed (1) -> indexing
        r_tie = _FakeRadarr(history_by_id={5: [
            {"id": 1, "eventType": "downloadFailed", "date": dt_fail, "downloadId": "dl-abc"},
            {"id": 2, "eventType": "downloadFolderImported", "date": dt_fail, "downloadId": "dl-abc"},
        ]})
        self.assertEqual(resolve_movie_inactive_outcome(card, {"id": 5, "hasFile": False}, r_tie)[0], "indexing")

        # Mismatched downloadId -> unclear (fail-closed)
        r_other = _FakeRadarr(history_by_id={5: [
            {"id": 2, "eventType": "downloadFailed", "date": dt_fail, "downloadId": "dl-other"},
        ]})
        self.assertEqual(resolve_movie_inactive_outcome(card, {"id": 5, "hasFile": False}, r_other)[0], "unclear")

        # API error -> unclear (fail-closed)
        r_err = _FakeRadarr(history_by_id={})
        self.assertEqual(resolve_movie_inactive_outcome(card, {"id": 5, "hasFile": False}, r_err)[0], "unclear")

        # hasFile=True -> indexing even if older downloadFailed exists
        self.assertEqual(resolve_movie_inactive_outcome(card, {"id": 5, "hasFile": True}, r_fail)[0], "indexing")

    def test_pipeline_manager_multi_season_outage_restart_refresh_deep_link_and_classic(self) -> None:
        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            now_ep = 1_798_416_000.0
            past = datetime.datetime.fromtimestamp(now_ep - 86400 * 3, tz=UTC).isoformat()
            future = datetime.datetime.fromtimestamp(now_ep + 86400 * 5, tz=UTC).isoformat()
            s1_eps = [
                {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "monitored": True, "hasFile": False, "airDateUtc": past},
                {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "monitored": True, "hasFile": False, "airDateUtc": future},
                {"id": 3, "seasonNumber": 2, "episodeNumber": 1, "monitored": True, "hasFile": False, "airDateUtc": past},
            ]
            series_list = [{"id": 7, "title": "Beacon", "tvdbId": 77, "seasons": [
                {"seasonNumber": 1, "monitored": True},
                {"seasonNumber": 2, "monitored": True},
            ]}]
            sonarr = _FakeSonarr(series_list=series_list, episodes_by_id={7: s1_eps})
            radarr = _FakeRadarr(movies=[{"id": 9, "title": "Harbor", "tmdbId": 99, "hasFile": False}])
            jf = _FakeJellyfin(
                series_items=[{"Id": "jf-s7", "Name": "Beacon", "ProviderIds": {"Tvdb": "77"}}],
                movie_items=[],
                eps_by_series={"jf-s7": []},
            )
            seerr = _FakeSeerr({"99": {"name": "Sam", "status": 2, "approved": True}})
            transport = DiscordLiveTransport(url, allow_loopback_http=True)

            # 1. Create two season cards + one movie card in pipeline mode (default minimize_data=True, show_requester=False)
            mgr = PipelineCardManager(
                transport,
                jellyfin=jf,
                radarr=radarr,
                sonarr=sonarr,
                seerr=seerr,
                max_creates_per_cycle=5,
                lang="de",
                card_style="modern",
                banners_enabled=banners_available(),
                minimize_data=True,
                show_requester=False,
                public_url="https://media.example.invalid",
            )
            sq = [
                {
                    "downloadId": "dl-s1", "seriesId": 7, "title": "Beacon.S01E01.1080p.H264",
                    "series": {"id": 7, "title": "Beacon", "tvdbId": 77},
                    "episode": {"seasonNumber": 1, "episodeNumber": 1},
                    "size": 1000 * 1024**2, "sizeleft": 500 * 1024**2,
                    "status": "downloading", "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok",
                },
                {
                    "downloadId": "dl-s2", "seriesId": 7, "title": "Beacon.S02E01.1080p.H264",
                    "series": {"id": 7, "title": "Beacon", "tvdbId": 77},
                    "episode": {"seasonNumber": 2, "episodeNumber": 1},
                    "size": 1000 * 1024**2, "sizeleft": 800 * 1024**2,
                    "status": "queued", "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok",
                },
            ]
            rq = [
                {
                    "downloadId": "dl-m9", "movieId": 9, "title": "Harbor.2025.1080p.HEVC",
                    "movie": {"id": 9, "title": "Harbor", "year": 2025, "tmdbId": 99},
                    "size": 2000 * 1024**2, "sizeleft": 1000 * 1024**2,
                    "status": "downloading", "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok",
                },
            ]
            sab_q = {"queue": {"kbpersec": "10240", "slots": [
                {"nzo_id": "dl-s1", "status": "Downloading", "mb": "1000", "mbleft": "500"},
                {"nzo_id": "dl-s2", "status": "Queued", "mb": "1000", "mbleft": "800"},
                {"nzo_id": "dl-m9", "status": "Queued", "mb": "2000", "mbleft": "1000"},
            ]}}
            res = mgr.sync(now_epoch=now_ep, apply_actions=True, mount_ok=True, sab_queue=sab_q, sonarr_queue=sq, radarr_queue=rq)
            self.assertTrue(res["ok"])
            self.assertEqual(set(mgr.export().keys()), {"series_7_s1", "series_7_s2", "movie_9"})
            self.assertEqual(seerr.calls, 0)  # show_requester=False makes ZERO Seerr calls!
            if banners_available():
                self.assertEqual(len(state.multipart_calls), 3)
                for _, _, mp_payload, _ in state.multipart_calls:
                    alt = mp_payload["attachments"][0]["description"]
                    self.assertNotIn("%", alt)
                    self.assertNotIn("Download läuft", alt)

            # 2. Restart persistence: new instance loads state and avoids duplicate POSTs
            exported = mgr.export()
            mgr2 = PipelineCardManager(
                transport,
                jellyfin=jf,
                radarr=radarr,
                sonarr=sonarr,
                seerr=seerr,
                lang="de",
                card_style="modern",
                banners_enabled=banners_available(),
                minimize_data=True,
                show_requester=False,
                public_url="https://media.example.invalid",
            )
            mgr2.load(exported)
            posts_before = len([c for c in state.calls if c[0] == "POST"])
            # 3. Partial outage: sonarr_queue=None keeps TV cards untouched while movie finishes!
            radarr._movies = [{"id": 9, "title": "Harbor", "tmdbId": 99, "hasFile": True}]
            jf.movie_items = [_playable_item("jf-m9", name="Harbor", tmdb="99")]
            res2 = mgr2.sync(now_epoch=now_ep + 10, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=None, radarr_queue=[])
            self.assertIn("series_7_s1", mgr2.export())
            self.assertIn("series_7_s2", mgr2.export())
            self.assertNotIn("movie_9", mgr2.export())
            self.assertEqual(len([c for c in state.calls if c[0] == "POST"]), posts_before)
            last_patch = [c for c in state.calls if c[0] == "PATCH"][-1][2]["embeds"][0]
            self.assertIn("Jetzt in Jellyfin verfügbar", last_patch["description"])
            self.assertEqual(last_patch["url"], "https://media.example.invalid/web/#/details?id=jf-m9")
            self.assertTrue(any(a["op"] == "skip_api_unavailable" for a in res2["actions"]))

            # 4. Jellyfin outage on TV indexing -> fail-closed (no refresh, no pop, no fake completion)
            jf.series_items = None
            mgr2.sync(now_epoch=now_ep + 120, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
            self.assertIn("series_7_s1", mgr2.export())
            self.assertEqual(len(jf.refresh_calls), 0)

            # 5. Movie with hasFile=True not yet playable in Jellyfin -> indexing + fallback refresh capped at 2 & gated on mount_ok
            jf.series_items = [{"Id": "jf-s7", "Name": "Beacon", "ProviderIds": {"Tvdb": "77"}}]
            jf.movie_items = []
            radarr._movies.append({"id": 12, "title": "Index Test", "tmdbId": 120, "hasFile": True})
            mgr2._cards["movie_12"] = {
                "message_id": "msg-idx-12", "m_type": "movie", "id": 12, "title": "Index Test",
                "display_header": "Index Test (2025)", "tmdb_id": 120, "last_active": now_ep + 100,
                "last_update": now_ep + 100, "last_stage": "movie|downloading|0|False|dl-12",
                "has_banner": False, "banner_fp": "",
            }
            mgr2.sync(now_epoch=now_ep + 130, apply_actions=True, mount_ok=False, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
            mgr2.sync(now_epoch=now_ep + 200, apply_actions=True, mount_ok=False, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
            self.assertEqual(len(jf.refresh_calls), 0)  # blocked while mount_ok=False!
            mgr2.sync(now_epoch=now_ep + 210, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
            mgr2.sync(now_epoch=now_ep + 520, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
            mgr2.sync(now_epoch=now_ep + 900, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
            self.assertEqual(len(jf.refresh_calls), 2)  # capped at MAX_INDEXING_REFRESH_ATTEMPTS = 2!
            mgr2._cards.pop("movie_12", None)

            # 6. Orphan deletion when series season becomes unmonitored
            s1_eps_unmon = [e for e in s1_eps if e["seasonNumber"] != 2]
            sonarr._eps[7] = s1_eps_unmon
            mgr2.sync(now_epoch=now_ep + 910, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
            self.assertNotIn("series_7_s2", mgr2.export())
            self.assertGreaterEqual(len([c for c in state.calls if c[0] == "DELETE"]), 1)

            # 7. Verified completion of S01 shows upcoming confirmed E02 + zero PNG re-upload
            mp_count_before = len(state.multipart_calls)
            jf.eps_by_series["jf-s7"] = [_playable_item("jf-e1", name="Ep 1", tvdb="77", season=1, ep=1)]
            mgr2.sync(now_epoch=now_ep + 920, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
            self.assertNotIn("series_7_s1", mgr2.export())
            self.assertEqual(len(state.multipart_calls), mp_count_before)
            s1_done = [c for c in state.calls if c[0] == "PATCH"][-1][2]["embeds"][0]
            self.assertIn("1 von 2 Folgen in Jellyfin verfügbar", s1_done["description"])
            self.assertIn("voraussichtlich am", s1_done["description"])

            # 8. Classic mode emits ZERO multipart banners and uses block bars
            mgr_cls = PipelineCardManager(
                transport,
                jellyfin=jf,
                radarr=radarr,
                sonarr=sonarr,
                lang="en",
                card_style="classic",
            )
            mp_cls_before = len(state.multipart_calls)
            mgr_cls.sync(now_epoch=now_ep, apply_actions=True, mount_ok=True, sab_queue=sab_q, sonarr_queue=[], radarr_queue=rq)
            self.assertEqual(len(state.multipart_calls), mp_cls_before)
            cls_post = [c for c in state.calls if c[0] == "POST"][-1][2]["embeds"][0]
            self.assertIn("█", cls_post["description"])
            self.assertNotIn("image", cls_post)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_failed_discord_patch_does_not_commit_signature_and_respects_minimize_data(self) -> None:
        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            now_ep = 1_798_416_000.0
            radarr = _FakeRadarr(
                movies=[{"id": 3, "title": "Quiet Film", "tmdbId": 33, "hasFile": False}],
                failed_by_id={3: [{
                    "eventType": "downloadFailed",
                    "date": datetime.datetime.fromtimestamp(now_ep - 60, tz=UTC).isoformat(),
                    "data": {"message": "token=SECRET_FAILOVER_TOKEN /private/path"},
                }]},
            )
            jf = _FakeJellyfin(movie_items=[])
            mgr = PipelineCardManager(
                DiscordLiveTransport(url, allow_loopback_http=True),
                jellyfin=jf,
                radarr=radarr,
                lang="en",
                banners_enabled=False,
                minimize_data=True,
            )
            rq = [{
                "downloadId": "dl-3", "movieId": 3, "title": "Quiet.Film.2025.1080p.H264",
                "movie": {"id": 3, "title": "Quiet Film", "year": 2025, "tmdbId": 33},
                "size": 1000 * 1024**2, "sizeleft": 800 * 1024**2,
                "status": "downloading", "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok",
            }]
            sab_q = {"queue": {"kbpersec": "5120", "slots": [
                {"nzo_id": "dl-3", "status": "Downloading", "mb": "1000", "mbleft": "800"},
            ]}}
            mgr.sync(now_epoch=now_ep, apply_actions=True, sab_queue=sab_q, sonarr_queue=[], radarr_queue=rq)
            posted = json.dumps([c for c in state.calls if c[0] == "POST"][0][2])
            self.assertIn("Automatic failover", posted)
            self.assertNotIn("SECRET_FAILOVER_TOKEN", posted)
            self.assertNotIn("/private/path", posted)

            prev_fp = mgr.export()["movie_3"]["fingerprint"]
            prev_ts = mgr.export()["movie_3"]["last_update"]
            rq[0]["sizeleft"] = 200 * 1024**2
            sab_q["queue"]["slots"][0]["mbleft"] = "200"
            with mock.patch.object(mgr.transport, "edit_message", return_value=(False, "http_503")):
                r_fail = mgr.sync(now_epoch=now_ep + 60, apply_actions=True, sab_queue=sab_q, sonarr_queue=[], radarr_queue=rq)
            self.assertFalse(r_fail["ok"])
            self.assertEqual(mgr.export()["movie_3"]["fingerprint"], prev_fp)
            self.assertEqual(mgr.export()["movie_3"]["last_update"], prev_ts)
        finally:
            srv.shutdown()
            srv.server_close()


class TestPipelineRegressionFixes(unittest.TestCase):
    """Regression suite for fixes (A) backdrop URL, (B) keep_hero before fetch,
    (C) static banner timestamp sanitization, (D) season-pack overlap dedup,
    plus real-schema series tvdbId requester & queue.kbpersec verification.
    """

    @unittest.skipUnless(banners_available(), "Pillow not installed")
    def test_a_and_b_backdrop_fanart_url_and_keep_hero_skips_artwork_fetch(self) -> None:
        from toolkit import sync_pipeline_cards as spc

        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            now_ep = 1_798_416_000.0
            poster_a = _tiny_png_bytes((20, 80, 140), (64, 96))
            poster_b = _tiny_png_bytes((140, 40, 60), (64, 96))
            backdrop_a = _tiny_png_bytes((30, 50, 70), (160, 90))
            fetch_log: list[str] = []

            def _fake_fetch(img_url: str, **_kw):
                fetch_log.append(img_url)
                if "poster-b" in img_url:
                    return poster_b
                if "poster" in img_url:
                    return poster_a
                if "fanart" in img_url:
                    return backdrop_a
                return None

            sonarr = _FakeSonarr(
                series_list=[{"id": 1, "title": "Ridge", "tvdbId": 501, "seasons": [{"seasonNumber": 1, "monitored": True}]}],
                episodes_by_id={1: [
                    {"id": 10, "seasonNumber": 1, "episodeNumber": 1, "monitored": True, "hasFile": False,
                     "airDateUtc": datetime.datetime.fromtimestamp(now_ep - 86400, tz=UTC).isoformat()},
                ]},
            )
            jf = _FakeJellyfin(series_items=[{"Id": "jf-1", "Name": "Ridge", "ProviderIds": {"Tvdb": "501"}}], eps_by_series={"jf-1": []})
            mgr = PipelineCardManager(
                DiscordLiveTransport(url, allow_loopback_http=True),
                jellyfin=jf,
                sonarr=sonarr,
                lang="de",
                card_style="modern",
                banners_enabled=True,
                minimize_data=False,
            )

            # (A) Compat fallback: direct dict with only banner_url still resolves backdrop bytes
            with mock.patch.object(spc, "fetch_safe_artwork_bytes", side_effect=_fake_fetch):
                p_b, b_b = mgr._resolve_artwork_bytes({"banner_url": "https://artworks.thetvdb.com/fanart-only.jpg"})
            self.assertIsNone(p_b)
            self.assertEqual(b_b, backdrop_a)
            self.assertEqual(fetch_log, ["https://artworks.thetvdb.com/fanart-only.jpg"])
            fetch_log.clear()

            # (A) _collect_groups populates backdrop_url + banner_url from fanart image
            sq = [{
                "downloadId": "dl-r1", "seriesId": 1, "title": "Ridge.S01E01.1080p.H264",
                "series": {
                    "id": 1, "title": "Ridge", "tvdbId": 501,
                    "images": [
                        {"coverType": "poster", "remoteUrl": "https://artworks.thetvdb.com/poster-a.jpg"},
                        {"coverType": "fanart", "remoteUrl": "https://artworks.thetvdb.com/fanart-a.jpg"},
                    ],
                },
                "episode": {"seasonNumber": 1, "episodeNumber": 1},
                "status": "downloading", "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok",
            }]
            sab_q = {"queue": {"kbpersec": "10240", "slots": [
                {"nzo_id": "dl-r1", "status": "Downloading", "mb": "1000", "mbleft": "800"},
            ]}}
            render_calls = 0
            orig_render = spc.render_media_banner

            def _spy_render(*args, **kwargs):
                nonlocal render_calls
                render_calls += 1
                return orig_render(*args, **kwargs)

            with mock.patch.object(spc, "fetch_safe_artwork_bytes", side_effect=_fake_fetch), \
                 mock.patch.object(spc, "render_media_banner", side_effect=_spy_render):
                # Dry-run makes ZERO artwork fetches and ZERO renders
                mgr.sync(now_epoch=now_ep, apply_actions=False, sab_queue=sab_q, sonarr_queue=sq, radarr_queue=[])
                self.assertEqual(fetch_log, [])
                self.assertEqual(render_calls, 0)

                # Initial POST fetches both poster + fanart backdrop exactly once
                mgr.sync(now_epoch=now_ep, apply_actions=True, sab_queue=sab_q, sonarr_queue=sq, radarr_queue=[])
                self.assertEqual(len(fetch_log), 2)
                self.assertIn("https://artworks.thetvdb.com/poster-a.jpg", fetch_log)
                self.assertIn("https://artworks.thetvdb.com/fanart-a.jpg", fetch_log)
                self.assertEqual(render_calls, 1)
                self.assertEqual(len(state.multipart_calls), 1)
                self.assertEqual(mgr.export()["series_1_s1"]["backdrop_url"], "https://artworks.thetvdb.com/fanart-a.jpg")

                # (B) Pure progress/speed/ETA PATCHes: ZERO additional artwork requests, renders, or uploads!
                sab_q["queue"]["kbpersec"] = "18432"
                sab_q["queue"]["slots"][0]["mbleft"] = "400"
                mgr.sync(now_epoch=now_ep + 45, apply_actions=True, sab_queue=sab_q, sonarr_queue=sq, radarr_queue=[])
                self.assertEqual(len(fetch_log), 2)
                self.assertEqual(render_calls, 1)
                self.assertEqual(len(state.multipart_calls), 1)

                # (B) Quality change triggers re-fetch, re-render, and re-upload
                sq[0]["title"] = "Ridge.S01E01.2160p.HEVC"
                mgr.sync(now_epoch=now_ep + 90, apply_actions=True, sab_queue=sab_q, sonarr_queue=sq, radarr_queue=[])
                self.assertEqual(len(fetch_log), 4)
                self.assertEqual(render_calls, 2)
                self.assertEqual(len(state.multipart_calls), 2)

                # (B) Artwork URL change triggers re-fetch, re-render, and re-upload
                sq[0]["series"]["images"][0]["remoteUrl"] = "https://artworks.thetvdb.com/poster-b.jpg"
                mgr.sync(now_epoch=now_ep + 140, apply_actions=True, sab_queue=sab_q, sonarr_queue=sq, radarr_queue=[])
                self.assertEqual(len(fetch_log), 6)
                self.assertEqual(render_calls, 3)
                self.assertEqual(len(state.multipart_calls), 3)

            # (A) minimize_data=True never fetches remote artwork URLs
            fetch_log.clear()
            mgr_min = PipelineCardManager(
                DiscordLiveTransport(url, allow_loopback_http=True),
                jellyfin=jf, sonarr=sonarr, lang="de", banners_enabled=True, minimize_data=True,
            )
            with mock.patch.object(spc, "fetch_safe_artwork_bytes", side_effect=_fake_fetch):
                mgr_min.sync(now_epoch=now_ep + 200, apply_actions=True, sab_queue=sab_q, sonarr_queue=sq, radarr_queue=[])
            self.assertEqual(fetch_log, [])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_c_status_banner_replaces_discord_timestamp_and_keeps_native_embed_markup(self) -> None:
        import tempfile
        import media_sync as ms_mod
        from toolkit.sync_banners import _clean_plain, render_status_banner
        from toolkit.sync_cards import build_event_card

        raw_de = "Suche pausiert · Nächste Prüfung frühestens <t:1798443000:R>"
        raw_en = "Search paused · next check <t:1798443000:R>"
        clean_de = _clean_plain(raw_de, lang="de")
        clean_en = _clean_plain(raw_en, lang="en")
        self.assertNotIn("<t:", clean_de)
        self.assertNotIn(":R>", clean_de)
        self.assertIn("28.12.2026 07:30 UTC", clean_de)
        self.assertNotIn("<t:", clean_en)
        self.assertNotIn(":R>", clean_en)
        self.assertIn("2026-12-28 07:30 UTC", clean_en)
        self.assertIn("später", _clean_plain("Bad <t:99999999999999999:R>", lang="de"))

        if banners_available():
            drawn_texts: list[str] = []
            from PIL import ImageDraw

            orig_text = ImageDraw.ImageDraw.text

            def _spy_text(self_draw, xy, text, *args, **kwargs):
                drawn_texts.append(str(text))
                return orig_text(self_draw, xy, text, *args, **kwargs)

            with tempfile.TemporaryDirectory() as td:
                s = SyncSettings(
                    data_dir=td, media_dir=td, require_separate_device=False,
                    state_file=str(Path(td) / "st.json"), heartbeat_file=str(Path(td) / "hb"),
                    dry_run=False, notify_format="discord", discord_card_style="modern",
                    notify_webhook_url="https://discord.com/api/webhooks/1/tok",
                )
                daemon = ms_mod.MediaSyncRuntime(s, apply=True)
                daemon.notifier.lang = "de"
                sent: list[tuple[str, list[str], bytes | None]] = []
                daemon.notifier.send = lambda title, lines, **_kw: (sent.append((title, list(lines), _kw.get("banner_bytes"))), (True, "sent"))[1]  # type: ignore[method-assign]
                with mock.patch.object(ImageDraw.ImageDraw, "text", new=_spy_text):
                    card = build_event_card("SERIENSUCHE", "Harbor Log", [raw_de], severity="warn")
                    daemon._emit_card("backlog_lockout:sonarr:1", card, now=100.0)
                self.assertEqual(len(sent), 1)
                # Native embed lines MUST still carry the live Discord relative timestamp!
                self.assertIn("<t:1798443000:R>", sent[0][1][0])
                # Static PNG banner MUST NOT contain raw Discord timestamp markup!
                self.assertIsInstance(sent[0][2], bytes)
                self.assertTrue(any("28.12.2026 07:30 UTC" in t for t in drawn_texts))
                self.assertFalse(any("<t:" in t for t in drawn_texts))
                # Direct render_status_banner call also sanitizes timestamps
                drawn_texts.clear()
                with mock.patch.object(ImageDraw.ImageDraw, "text", new=_spy_text):
                    self.assertIsInstance(render_status_banner(eyebrow="SEARCH", title="Series", subtitle=raw_en, lang="en"), bytes)
                self.assertTrue(any("2026-12-28 07:30 UTC" in t for t in drawn_texts))
                self.assertFalse(any("<t:" in t for t in drawn_texts))

    def test_d_season_pack_overlap_deduplication_and_independent_jobs(self) -> None:
        now_dt = datetime.datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
        past = (now_dt - datetime.timedelta(days=2)).isoformat().replace("+00:00", "Z")
        eps = [{"id": i, "seasonNumber": 1, "episodeNumber": i, "monitored": True, "hasFile": False, "airDateUtc": past} for i in range(1, 7)]

        def _rec(dl_id: str, ep_num: int | None, status: str = "queued") -> dict:
            rec: dict = {
                "downloadId": dl_id, "seriesId": 1, "title": f"Series.{dl_id}.1080p.H264",
                "series": {"id": 1, "title": "Series"},
                "status": status, "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok",
            }
            if ep_num is not None:
                rec["episode"] = {"seasonNumber": 1, "episodeNumber": ep_num}
            return rec

        base_group = {
            "m_type": "tv", "id": 1, "title": "Series", "season": 1,
            "season_eps": eps, "aired_eps": eps, "verified_nums": set(), "active_target_ep": 1,
        }

        # Case 1: Pack (E01-E05, 5000 MiB) + E04 (1800 MiB) + E05 (1900 MiB), pack is top_nzo
        # -> NO double-counted 8700 MiB (8.50 GiB) summary line!
        sab1 = PipelineSabSnapshot.from_queue({"queue": {"kbpersec": "15360", "slots": [
            {"nzo_id": "dl-pack", "status": "Downloading", "mb": "6000", "mbleft": "5000"},
            {"nzo_id": "dl-e04", "status": "Downloading", "mb": "2000", "mbleft": "1800"},
            {"nzo_id": "dl-e05", "status": "Downloading", "mb": "2000", "mbleft": "1900"},
        ]}})
        recs1 = [_rec("dl-pack", n, "downloading") for n in range(1, 6)] + [_rec("dl-e04", 4), _rec("dl-e05", 5)]
        emb1 = render_pipeline_tv_card({**base_group, "queue_records": recs1}, sab1, lang="de", now_dt=now_dt)["payload"]["embeds"][0]
        self.assertNotIn("Offene Downloads dieser Staffel", json.dumps(emb1, ensure_ascii=False))

        # Case 2: Same overlap, but E04 is currently top_nzo -> sum shows ONLY pack (5000 MiB = 4,88 GiB), NOT 8,50 GiB!
        sab2 = PipelineSabSnapshot.from_queue({"queue": {"kbpersec": "15360", "slots": [
            {"nzo_id": "dl-e04", "status": "Downloading", "mb": "2000", "mbleft": "1800"},
            {"nzo_id": "dl-e05", "status": "Queued", "mb": "2000", "mbleft": "1900"},
            {"nzo_id": "dl-pack", "status": "Queued", "mb": "6000", "mbleft": "5000"},
        ]}})
        emb2 = render_pipeline_tv_card({**base_group, "queue_records": recs1}, sab2, lang="de", now_dt=now_dt)["payload"]["embeds"][0]
        blob2 = json.dumps(emb2, ensure_ascii=False)
        self.assertIn("4,88 GiB übrig", blob2)
        self.assertNotIn("8,50 GiB", blob2)
        self.assertNotIn("überlappung", blob2.lower())

        # Case 3: Pack (E01-E05, 5000 MiB) + E04 (1800 MiB) + E05 (1900 MiB) + INDEPENDENT E06 (600 MiB)
        # -> exact sum = 5000 + 600 = 5600 MiB = 5,47 GiB (E06 MUST be kept!)
        sab3 = PipelineSabSnapshot.from_queue({"queue": {"kbpersec": "15360", "slots": [
            {"nzo_id": "dl-pack", "status": "Downloading", "mb": "6000", "mbleft": "5000"},
            {"nzo_id": "dl-e04", "status": "Queued", "mb": "2000", "mbleft": "1800"},
            {"nzo_id": "dl-e05", "status": "Queued", "mb": "2000", "mbleft": "1900"},
            {"nzo_id": "dl-e06", "status": "Queued", "mb": "700", "mbleft": "600"},
        ]}})
        recs3 = recs1 + [_rec("dl-e06", 6)]
        emb3 = render_pipeline_tv_card({**base_group, "queue_records": recs3}, sab3, lang="de", now_dt=now_dt)["payload"]["embeds"][0]
        blob3 = json.dumps(emb3, ensure_ascii=False)
        self.assertIn("5,47 GiB übrig", blob3)
        self.assertNotIn("9,08 GiB", blob3)

        # Case 4: Exact duplicate grabs for E04 -> active kept, duplicate dropped (no 2,00 GiB line)
        sab4 = PipelineSabSnapshot.from_queue({"queue": {"kbpersec": "10240", "slots": [
            {"nzo_id": "dl-e04-a", "status": "Downloading", "mb": "1024", "mbleft": "1024"},
            {"nzo_id": "dl-e04-b", "status": "Queued", "mb": "1024", "mbleft": "1024"},
        ]}})
        emb4 = render_pipeline_tv_card(
            {**base_group, "queue_records": [_rec("dl-e04-a", 4, "downloading"), _rec("dl-e04-b", 4, "queued")]},
            sab4, lang="de", now_dt=now_dt,
        )["payload"]["embeds"][0]
        self.assertNotIn("Offene Downloads dieser Staffel", json.dumps(emb4, ensure_ascii=False))

        # Case 5: Partial non-subset overlap ({1,2,3} + {2,3,4}) keeps both and annotates overlap honestly
        sab5 = PipelineSabSnapshot.from_queue({"queue": {"kbpersec": "10240", "slots": [
            {"nzo_id": "dl-pa", "status": "Downloading", "mb": "2500", "mbleft": "2000"},
            {"nzo_id": "dl-pb", "status": "Queued", "mb": "2500", "mbleft": "2000"},
        ]}})
        recs5 = [_rec("dl-pa", n) for n in (1, 2, 3)] + [_rec("dl-pb", n) for n in (2, 3, 4)]
        emb5 = render_pipeline_tv_card({**base_group, "queue_records": recs5}, sab5, lang="de", now_dt=now_dt)["payload"]["embeds"][0]
        self.assertIn("3,91 GiB übrig (inkl. Überlappung)", json.dumps(emb5, ensure_ascii=False))

        # Case 6: Independent record missing episodeNumber is NOT treated as an empty subset of a pack!
        sab6 = PipelineSabSnapshot.from_queue({"queue": {"kbpersec": "10240", "slots": [
            {"nzo_id": "dl-pack", "status": "Downloading", "mb": "6000", "mbleft": "5000"},
            {"nzo_id": "dl-noep", "status": "Queued", "mb": "500", "mbleft": "500"},
        ]}})
        recs6 = [_rec("dl-pack", n) for n in (1, 2, 3)] + [_rec("dl-noep", None)]
        emb6 = render_pipeline_tv_card({**base_group, "queue_records": recs6}, sab6, lang="de", now_dt=now_dt)["payload"]["embeds"][0]
        self.assertIn("5,37 GiB übrig", json.dumps(emb6, ensure_ascii=False))

    def test_series_requester_via_tvdb_only_and_sab_queue_level_speed_schema(self) -> None:
        # Real Seerr schema: TV request matched strictly by tvdbId (tmdbId absent/None)
        class _FakeSeerrHttp:
            def __init__(self) -> None:
                self.calls = 0

            def request(self, method, url, **_kw):
                self.calls += 1
                return 200, {
                    "pageInfo": {"results": 1},
                    "results": [{
                        "id": 99,
                        "status": 2,
                        "type": "tv",
                        "media": {"tmdbId": None, "tvdbId": 777444, "status": 3},
                        "requestedBy": {"displayName": "Jordan"},
                    }],
                }, None

        seerr_http = _FakeSeerrHttp()
        seerr_cli = RequestClient("http://127.0.0.1:5055", "k", http=seerr_http)
        now_dt = datetime.datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
        past = (now_dt - datetime.timedelta(days=1)).isoformat().replace("+00:00", "Z")
        eps = [
            {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "monitored": True, "hasFile": False, "airDateUtc": past},
            {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "monitored": True, "hasFile": False, "airDateUtc": past},
        ]

        # Real SABnzbd schema: speed lives strictly in queue.kbpersec (NO kbpersec inside slots[])
        sab_q = {
            "queue": {
                "kbpersec": "15360.0",
                "paused": False,
                "slots": [
                    {"nzo_id": "dl-tv-1", "status": "Downloading", "mb": "2048.0", "mbleft": "1024.0"},
                    {"nzo_id": "dl-tv-2", "status": "Downloading", "mb": "1024.0", "mbleft": "1024.0"},
                ],
            }
        }
        sonarr = _FakeSonarr(
            series_list=[{"id": 11, "title": "Beacon Line", "tvdbId": 777444, "tmdbId": None, "seasons": [{"seasonNumber": 1, "monitored": True}]}],
            episodes_by_id={11: eps},
        )
        jf = _FakeJellyfin(series_items=[{"Id": "jf-11", "Name": "Beacon Line", "ProviderIds": {"Tvdb": "777444"}}], eps_by_series={"jf-11": []})
        sq = [
            {
                "downloadId": "dl-tv-1", "seriesId": 11, "title": "Beacon.Line.S01E01.1080p.H264",
                "series": {"id": 11, "title": "Beacon Line", "tvdbId": 777444, "tmdbId": None},
                "episode": {"seasonNumber": 1, "episodeNumber": 1},
                "status": "downloading", "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok",
            },
            {
                "downloadId": "dl-tv-2", "seriesId": 11, "title": "Beacon.Line.S01E02.1080p.H264",
                "series": {"id": 11, "title": "Beacon Line", "tvdbId": 777444, "tmdbId": None},
                "episode": {"seasonNumber": 1, "episodeNumber": 2},
                "status": "downloading", "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok",
            },
        ]

        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            # Opt-out: ZERO Seerr API calls, no requester, speed still read from queue.kbpersec!
            mgr_off = PipelineCardManager(
                DiscordLiveTransport(url, allow_loopback_http=True),
                jellyfin=jf, sonarr=sonarr, seerr=seerr_cli,
                lang="de", banners_enabled=False, show_requester=False,
            )
            mgr_off.sync(now_epoch=now_dt.timestamp(), apply_actions=True, sab_queue=sab_q, sonarr_queue=sq, radarr_queue=[])
            self.assertEqual(seerr_http.calls, 0)
            emb_off = [c for c in state.calls if c[0] == "POST"][-1][2]["embeds"][0]
            self.assertNotIn("Jordan", json.dumps(emb_off, ensure_ascii=False))
            self.assertNotIn("Anfrage genehmigt", json.dumps(emb_off, ensure_ascii=False))
            tempo_field = next(f for f in emb_off["fields"] if f["name"] == "Tempo")
            self.assertEqual(tempo_field["value"], "15,0 MiB/s")

            # Opt-in: Seerr matched strictly via tvdbId (tmdbId=None), displays requester + real status!
            mgr_on = PipelineCardManager(
                DiscordLiveTransport(url, allow_loopback_http=True),
                jellyfin=jf, sonarr=sonarr, seerr=seerr_cli,
                lang="de", banners_enabled=False, show_requester=True,
            )
            mgr_on.sync(now_epoch=now_dt.timestamp(), apply_actions=True, sab_queue=sab_q, sonarr_queue=sq, radarr_queue=[])
            self.assertEqual(seerr_http.calls, 1)
            emb_on = [c for c in state.calls if c[0] == "POST"][-1][2]["embeds"][0]
            self.assertIn("Anfrage genehmigt", emb_on["description"])
            self.assertTrue(any(f["name"] == "Angefragt von Jordan" for f in emb_on["fields"]))
            self.assertIn("Wartet auf E01", next(f["value"] for f in emb_on["fields"] if f["name"] == "Folgen"))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
