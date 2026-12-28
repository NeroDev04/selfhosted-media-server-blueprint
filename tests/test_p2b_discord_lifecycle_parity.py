"""P2-B regression tests: Discord status, rate-limit, banner lifecycle, delay filtering, and client hardening."""

from __future__ import annotations

from io import BytesIO
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import media_sync  # noqa: E402
from toolkit import notify as notify_mod  # noqa: E402
from toolkit.http_client import extract_http_retry_after, header_get_ci  # noqa: E402
from toolkit.scan_guard import (  # noqa: E402
    STATUS_HEALTHY,
    STATUS_MANUAL_CONFIRM,
    STATUS_OUTAGE,
    default_scan_guard_state,
    evaluate_scan_guard,
)
from toolkit.storage import StorageGuard  # noqa: E402
from toolkit.sync_banners import (  # noqa: E402
    MEDIA_BANNER_SIZE,
    STATUS_BANNER_SIZE,
    STORAGE_BANNER_SIZE,
    banners_available,
    render_media_banner,
    render_status_banner,
    render_storage_banner,
)
from toolkit.sync_cards import format_size_mb, render_progress_bar  # noqa: E402
from toolkit.sync_clients import ArrApiClient, JellyfinApiClient  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_live_cards import DiscordLiveTransport, format_eta, validate_poster_url  # noqa: E402
from toolkit.sync_media_ops import RetryCircuitBreaker, classify_queue_record, is_delayed_queue_record  # noqa: E402
from toolkit.sync_pipeline_cards import (  # noqa: E402
    DORMANT_CARD_CHECK_INTERVAL_SEC,
    INACTIVE_CARD_EXPIRY_SEC,
    MAX_PROGRESS_PATCHES_PER_CYCLE,
    PipelineCardManager,
    _format_duration_sec,
    _render_failed_payload,
    _render_indexing_payload,
    _render_success_payload,
)
from toolkit.sync_tasks import run_queue_healing_task  # noqa: E402


class _FakeTransport:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict, bytes | None, str]] = []
        self.edits: list[tuple[str, dict, bytes | None, str, bool, bool]] = []
        self.deletes: list[str] = []

    def is_valid(self) -> tuple[bool, str]:
        return True, "ok"

    def create_message(self, payload: dict, *, image_bytes: bytes | None = None, image_alt: str = "") -> tuple[str, str]:
        mid = f"msg{len(self.posts) + 1}"
        self.posts.append((mid, payload, image_bytes, image_alt))
        return mid, "created"

    def edit_message(
        self,
        message_id: str,
        payload: dict,
        *,
        image_bytes: bytes | None = None,
        image_alt: str = "",
        keep_hero: bool = False,
        clear_attachments: bool = False,
    ) -> tuple[bool, str]:
        self.edits.append((message_id, payload, image_bytes, image_alt, keep_hero, clear_attachments))
        return True, "edited"

    def delete_message(self, message_id: str) -> tuple[bool, str]:
        self.deletes.append(message_id)
        return True, "deleted"


class _FakeSonarr:
    configured = True

    def __init__(self, series_list: list[dict], episodes: list[dict]) -> None:
        self._series = series_list
        self._episodes = episodes

    def library(self, endpoint: str) -> list[dict]:
        return self._series if "series" in endpoint else []

    def episodes(self, _series_id: int) -> list[dict]:
        return self._episodes

    def episode_files(self, _series_id: int) -> list[dict]:
        return []

    def queue(self, *, include_details: bool = True) -> list[dict]:
        return []


class _FakeRadarr:
    configured = True

    def __init__(self, movies: list[dict], history: list[dict] | None = None) -> None:
        self._movies = movies
        self._history = history or []

    def library(self, endpoint: str) -> list[dict]:
        return self._movies if "movie" in endpoint else []

    def movie_history(self, _movie_id: int, timeout: float = 6.0) -> list[dict]:
        return list(self._history)

    def queue(self, *, include_details: bool = True) -> list[dict]:
        return []


class _FakeJellyfin:
    configured = True

    def __init__(self, *, movies: list[dict] | None = None, series: list[dict] | None = None, eps: list[dict] | None = None) -> None:
        self._movies = movies if movies is not None else []
        self._series = series if series is not None else []
        self._eps = eps if eps is not None else []
        self.refresh_calls = 0

    def search_items(self, item_type: str = "Series", *_a, **_kw) -> list[dict]:
        return self._movies if item_type == "Movie" else self._series

    def episodes_of_series(self, *_a, **_kw) -> list[dict]:
        return self._eps

    def series_episodes(self, *_a, **_kw) -> list[dict]:
        return self._eps

    def items(self, item_types: str = "Movie,Series", **_kw) -> list[dict]:
        if "Movie" in item_types:
            return self._movies
        return self._series

    def trigger_refresh(self, **_kw) -> bool:
        self.refresh_calls += 1
        return True


class _SeqOpener:
    def __init__(self, responses: list[tuple[int, dict[str, str], bytes]]) -> None:
        self._responses = list(responses)
        self.raised: list[urllib.error.HTTPError] = []

    def open(self, req, timeout=10):
        code, hdrs, body = self._responses.pop(0)
        exc = urllib.error.HTTPError(req.full_url, code, "Too Many Requests", hdrs, io.BytesIO(body))
        self.raised.append(exc)
        raise exc


class P2BDiscordLifecycleParityTests(unittest.TestCase):
    def test_discord_rate_limit_case_insensitive_and_max_cooldown(self) -> None:
        # Maps to Ref test_overhaul.py::test_discord_rate_limit_case_insensitive_and_max_cooldown
        self.assertEqual(header_get_ci({"retry-after": "10"}, "Retry-After"), "10")
        self.assertEqual(header_get_ci({"Retry-After": "3"}, "retry-after"), "3")
        self.assertIsNone(header_get_ci(None, "Retry-After"))

        with urllib.error.HTTPError(
            "https://discord.com/api/webhooks/1/tok",
            429,
            "limit",
            {"retry-after": "2"},
            io.BytesIO(b'{"retry_after": 12.5}'),
        ) as err_body:
            self.assertAlmostEqual(extract_http_retry_after(err_body, max_sec=60.0), 12.5, delta=0.01)

        with urllib.error.HTTPError(
            "https://discord.com/api/webhooks/1/tok",
            429,
            "limit",
            {"retry-after": "999"},
            io.BytesIO(b"{}"),
        ) as err_clamp:
            self.assertEqual(extract_http_retry_after(err_clamp, max_sec=60.0), 60.0)

        now_box = [100.0]
        transport = DiscordLiveTransport(
            "https://discord.com/api/webhooks/1/tok",
            time_fn=lambda: now_box[0],
        )
        seq_opener = _SeqOpener(
            [
                (429, {"retry-after": "10"}, b"{}"),
                (429, {"Retry-After": "1"}, b"{}"),
            ]
        )
        transport._opener = seq_opener
        st1, _b1, code1 = transport._request("POST", transport.webhook_url, {"content": "a"})
        self.assertEqual((st1, code1), (429, "http_429"))
        first_until = transport._cooldown_until
        self.assertAlmostEqual(first_until, 110.0, delta=0.01)

        # Simulate concurrent in-flight response arriving after cooldown was already set to 110.0.
        with mock.patch.object(transport, "_in_cooldown", return_value=False):
            st2, _b2, code2 = transport._request("PATCH", transport.webhook_url, {"content": "b"})
        self.assertEqual((st2, code2), (429, "http_429"))
        self.assertGreaterEqual(transport._cooldown_until, first_until)
        self.assertTrue(all(exc.closed for exc in seq_opener.raised))

        # WebhookNotifier: verify BOTH JSON and multipart branches honor lowercase headers, max(), and close().
        notifier = notify_mod.WebhookNotifier(
            "https://discord.com/api/webhooks/1/tok",
            notify_format="discord",
            card_style="modern",
        )
        fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        with mock.patch("toolkit.notify._NO_REDIRECT_NO_PROXY_OPENER") as m_open, mock.patch(
            "toolkit.notify.time.monotonic",
            return_value=200.0,
        ):
            n_err1 = urllib.error.HTTPError(
                notifier.webhook_url,
                429,
                "limit",
                {"retry-after": "10"},
                io.BytesIO(b"{}"),
            )
            m_open.open.side_effect = n_err1
            ok1, r1 = notifier.send("Alert", ["line"], banner_bytes=fake_png)
            self.assertEqual((ok1, r1), (False, "http_429"))
            self.assertTrue(n_err1.closed)
            c1 = notifier._cooldown_until
            self.assertAlmostEqual(c1, 210.0, delta=0.01)

            n_err2 = urllib.error.HTTPError(
                notifier.webhook_url,
                429,
                "limit",
                {"Retry-After": "1"},
                io.BytesIO(b"{}"),
            )
            m_open.open.side_effect = n_err2
            with mock.patch("toolkit.notify.time.monotonic", side_effect=[220.0, 200.0]):
                ok2, r2 = notifier.send("Alert", ["line"])
            self.assertEqual((ok2, r2), (False, "http_429"))
            self.assertTrue(n_err2.closed)
            self.assertGreaterEqual(notifier._cooldown_until, c1)

    def test_terminal_renderers_forward_poster_allowlist_and_resolver(self) -> None:
        card = {
            "m_type": "movie",
            "id": 42,
            "title": "Sample Film",
            "display_header": "Sample Film (2025)",
            "quality_tag": "1080p",
            "poster_url": "https://posters.example.org/item.jpg",
        }
        allow = frozenset({"posters.example.org"})
        seen_hosts: list[str] = []

        def _public_resolver(host: str) -> list[str]:
            seen_hosts.append(host)
            return ["93.184.216.34"]

        def _private_resolver(host: str) -> list[str]:
            seen_hosts.append(host)
            return ["192.168.1.50"]

        common_kw = dict(
            req_info=None,
            disk_info=None,
            mount_ok=True,
            source="media-sync",
            lang="en",
            card_style="modern",
            has_banner=False,
            show_requester=False,
            show_storage=False,
            minimize_data=False,
        )
        for builder, extra in (
            (_render_indexing_payload, {}),
            (_render_failed_payload, {"error_message": "boom", "source_title": None}),
            (_render_success_payload, {"verified_count": 1, "season_eps": [], "future_eps": [], "item_url": ""}),
        ):
            ok_emb = builder(
                card,
                **extra,
                **common_kw,
                allowed_poster_hosts=allow,
                resolve_poster_dns=True,
                poster_resolver_fn=_public_resolver,
            )["embeds"][0]
            self.assertEqual(ok_emb.get("thumbnail", {}).get("url"), "https://posters.example.org/item.jpg")

            blocked_host_emb = builder(
                card,
                **extra,
                **common_kw,
                allowed_poster_hosts=frozenset({"other.example.org"}),
                resolve_poster_dns=True,
                poster_resolver_fn=_public_resolver,
            )["embeds"][0]
            self.assertNotIn("thumbnail", blocked_host_emb)

            blocked_dns_emb = builder(
                card,
                **extra,
                **common_kw,
                allowed_poster_hosts=allow,
                resolve_poster_dns=True,
                poster_resolver_fn=_private_resolver,
            )["embeds"][0]
            self.assertNotIn("thumbnail", blocked_dns_emb)

        self.assertIn("posters.example.org", seen_hosts)

        # Verify PipelineCardManager forwards its configured host allowlist & resolver on terminal paths.
        tr = _FakeTransport()
        rad = _FakeRadarr(
            movies=[{"id": 42, "title": "Sample Film", "tmdbId": 420, "hasFile": True}],
        )
        jf = _FakeJellyfin(movies=[])
        mgr = PipelineCardManager(
            tr,
            radarr=rad,
            jellyfin=jf,
            banners_enabled=False,
            card_style="modern",
            minimize_data=False,
            allowed_poster_hosts=allow,
            resolve_poster_dns=True,
            poster_resolver_fn=_public_resolver,
        )
        mgr._cards["movie_42"] = {
            "message_id": "m42",
            "m_type": "movie",
            "id": 42,
            "title": "Sample Film",
            "display_header": "Sample Film (2025)",
            "tmdb_id": 420,
            "poster_url": "https://posters.example.org/item.jpg",
            "last_active": 1000.0,
            "last_update": 1000.0,
            "last_stage": "movie|downloading|0|False|dl42",
        }
        mgr.sync(now_epoch=1010.0, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
        self.assertEqual(tr.edits[-1][1]["embeds"][0].get("thumbnail", {}).get("url"), "https://posters.example.org/item.jpg")

    @unittest.skipUnless(banners_available(), "Pillow not installed")
    def test_show_indexing_persists_banner_fingerprints_and_reuses_hero(self) -> None:
        tr = _FakeTransport()
        rad = _FakeRadarr(movies=[{"id": 55, "title": "Harbor", "tmdbId": 550, "hasFile": True}])
        jf = _FakeJellyfin(movies=[])
        mgr = PipelineCardManager(
            tr,
            radarr=rad,
            jellyfin=jf,
            banners_enabled=True,
            card_style="modern",
            lang="de",
            minimize_data=True,
        )
        mgr._cards["movie_55"] = {
            "message_id": "m55",
            "m_type": "movie",
            "id": 55,
            "title": "Harbor",
            "display_header": "Harbor (2025)",
            "quality_tag": "1080p",
            "tmdb_id": 550,
            "last_active": 1000.0,
            "last_update": 1000.0,
            "last_stage": "movie|downloading|0|False|dl55",
            "has_banner": False,
            "banner_fp": "",
            "banner_meta_fp": "",
        }
        # First transition -> indexing renders banner ONCE and persists both fingerprints.
        mgr.sync(now_epoch=1010.0, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
        self.assertEqual(len(tr.edits), 1)
        self.assertIsNotNone(tr.edits[0][2])
        self.assertFalse(tr.edits[0][4])
        card_after = mgr.export()["movie_55"]
        self.assertTrue(card_after["has_banner"])
        self.assertTrue(card_after["banner_fp"])
        self.assertTrue(card_after["banner_meta_fp"])

        # Subsequent transition -> completed keeps existing hero with zero re-render/re-upload.
        jf._movies = [
            {
                "Id": "jf-55",
                "Name": "Harbor",
                "Type": "Movie",
                "ProviderIds": {"Tmdb": "550"},
                "RunTimeTicks": 60_000_000_000,
                "MediaSources": [
                    {
                        "Size": 500_000_000,
                        "MediaStreams": [{"Type": "Video", "Width": 1920, "Height": 1080, "Codec": "h264"}],
                    }
                ],
            }
        ]
        mgr.sync(now_epoch=1030.0, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
        self.assertEqual(len(tr.edits), 2)
        self.assertIsNone(tr.edits[1][2])
        self.assertTrue(tr.edits[1][4])
        self.assertNotIn("movie_55", mgr.export())

    def test_scan_guard_alert_routes_through_emit_card_with_dedup_and_error_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_d = root / "data"
            media_d = root / "media"
            data_d.mkdir()
            media_d.mkdir()
            (data_d / ".mount_ok").write_text("data-v1\n", encoding="utf-8")
            (media_d / ".mount_ok").write_text("media-v1\n", encoding="utf-8")
            state_file = root / "state.json"

            s = SyncSettings(
                data_dir=str(data_d),
                media_dir=str(media_d),
                require_separate_device=False,
                state_file=str(state_file),
                heartbeat_file=str(root / "hb"),
                dry_run=False,
                enable_scan_guard=True,
                scan_guard_stable_cycles=2,
                scan_guard_alerts_enabled=True,
                notify_webhook_url="https://discord.com/api/webhooks/1/synth",
                notify_format="discord",
                discord_card_style="modern",
            )
            rt = media_sync.MediaSyncRuntime(s, apply=True)
            calls: list[dict] = []

            def _fake_send(title, lines, **kw):
                calls.append({"title": title, "lines": list(lines), **kw})
                return (len(calls) != 1), ("http_500" if len(calls) == 1 else "sent")

            rt.notifier.send = _fake_send  # type: ignore[method-assign]
            # Healthy baseline
            rt.run_cycle(force_all=True, now_epoch=100.0)
            self.assertEqual(calls, [])

            # Outage 1: webhook fails -> routed through _emit_card, error logged, CardTracker key forgotten!
            media_bak = root / "media_bak"
            media_d.rename(media_bak)
            sum1 = rt.run_cycle(force_all=True, now_epoch=110.0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(sum1["events"][0]["event_type"], "storage_outage")
            if banners_available():
                self.assertIsNotNone(calls[0]["banner_bytes"])
            self.assertTrue(any("notify: http_500" in e for e in sum1["errors"]))
            self.assertNotIn("scan_guard:outage:110", rt.cards.export())

            # Within 60s retry backoff, repeated outage cycle emits no duplicate webhook.
            sum1b = rt.run_cycle(force_all=True, now_epoch=120.0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(sum1b["events"], [])

            # Recovery emits storage_recovered through _emit_card with dedup key recorded.
            media_bak.rename(media_d)
            rt.run_cycle(force_all=True, now_epoch=130.0)
            sum_rec = rt.run_cycle(force_all=True, now_epoch=140.0)
            self.assertEqual(len(calls), 2)
            self.assertEqual(sum_rec["events"][0]["event_type"], "storage_recovered")
            self.assertIn("scan_guard:recovered:110", rt.cards.export())

            # scan_guard_alerts_enabled=False never invokes notifier.send or _emit_card.
            s_off = SyncSettings(
                data_dir=str(data_d),
                media_dir=str(media_d),
                require_separate_device=False,
                state_file=str(root / "state_off.json"),
                heartbeat_file=str(root / "hb_off"),
                dry_run=False,
                enable_scan_guard=True,
                scan_guard_alerts_enabled=False,
                notify_webhook_url="https://discord.com/api/webhooks/1/synth",
                notify_format="discord",
            )
            rt_off = media_sync.MediaSyncRuntime(s_off, apply=True)
            off_calls: list = []
            rt_off.notifier.send = lambda *a, **kw: off_calls.append(a) or (True, "sent")  # type: ignore[method-assign]
            rt_off.run_cycle(force_all=True, now_epoch=200.0)
            media_d.rename(media_bak)
            sum_off = rt_off.run_cycle(force_all=True, now_epoch=210.0)
            media_bak.rename(media_d)
            self.assertEqual(sum_off["events"][0]["event_type"], "storage_outage")
            self.assertEqual(off_calls, [])

            # Dry-run leaves state untouched and emits zero webhooks.
            dry_state = root / "dry_state.json"
            s_dry = SyncSettings(
                data_dir=str(data_d),
                media_dir=str(media_d),
                require_separate_device=False,
                state_file=str(dry_state),
                dry_run=True,
                enable_scan_guard=True,
                scan_guard_alerts_enabled=True,
                notify_webhook_url="https://discord.com/api/webhooks/1/synth",
            )
            rt_dry = media_sync.MediaSyncRuntime(s_dry, apply=False)
            dry_calls: list = []
            rt_dry.notifier.send = lambda *a, **kw: dry_calls.append(a) or (True, "sent")  # type: ignore[method-assign]
            rt_dry.run_cycle(force_all=True, now_epoch=300.0)
            self.assertEqual(dry_calls, [])
            self.assertFalse(dry_state.exists())

    def test_scan_guard_de_en_localization_and_payloads(self) -> None:
        import json

        class _JfTasks:
            configured = True

            def __init__(self) -> None:
                self.triggers = [{"Type": "IntervalTrigger", "IntervalTicks": 1000}]

            def sessions(self):
                return []

            def scheduled_tasks(self):
                return [{"Id": "t1", "Key": "RefreshLibrary", "Triggers": list(self.triggers)}]

            def update_task_triggers(self, _task_id: str, triggers: list) -> bool:
                self.triggers = list(triggers)
                return True

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_d = root / "data"
            media_d = root / "media"
            data_d.mkdir()
            media_d.mkdir()
            (data_d / ".mount_ok").write_text("data-v1\n", encoding="utf-8")
            (media_d / ".mount_ok").write_text("media-v1\n", encoding="utf-8")

            # Direct evaluate_scan_guard: de, en, and unsupported-lang fallback -> en across all 3 event cards.
            for lang, exp_outage, exp_reason, exp_mismatch, exp_diffs, exp_recovered, exp_triggers in (
                (
                    "de",
                    "Speicherausfall — Scan-Schutz aktiv",
                    "Ursache:",
                    "Mount-Identität geändert — Manuelle Bestätigung erforderlich",
                    "Abweichungen:",
                    "Speicher wiederhergestellt — Scan-Schutz aufgehoben",
                    "Jellyfin-Trigger für RefreshLibrary wurden wiederhergestellt.",
                ),
                (
                    "en",
                    "Storage Outage — Scan Guard Active",
                    "Reason:",
                    "Mount Identity Changed — Manual Confirmation Required",
                    "Diffs:",
                    "Storage Recovered — Scan Guard Cleared",
                    "Restored Jellyfin RefreshLibrary task triggers.",
                ),
                (
                    "fr",
                    "Storage Outage — Scan Guard Active",
                    "Reason:",
                    "Mount Identity Changed — Manual Confirmation Required",
                    "Diffs:",
                    "Storage Recovered — Scan Guard Cleared",
                    "Restored Jellyfin RefreshLibrary task triggers.",
                ),
            ):
                guard = StorageGuard(data_dir=str(data_d), media_dir=str(media_d), require_separate_device=False)
                st = default_scan_guard_state()
                jf = _JfTasks()
                evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=1, pause_jellyfin_task=True, jellyfin=jf, apply_actions=True, now=10.0, lang=lang)

                saved = root / f"canary_{lang}"
                (media_d / ".mount_ok").rename(saved)
                r_out = evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=1, pause_jellyfin_task=True, jellyfin=jf, apply_actions=True, now=20.0, lang=lang)
                self.assertEqual(r_out["status"], STATUS_OUTAGE)
                out_card = r_out["cards"][0][1]
                self.assertEqual(out_card["event_type"], "storage_outage")
                self.assertEqual(out_card["title"], exp_outage)
                self.assertTrue(any(line.startswith(exp_reason) for line in out_card["lines"]))

                # Identity mismatch via new file with distinct content/inode while original canary is held aside
                (media_d / ".mount_ok").write_text("fallback-v2\n", encoding="utf-8")
                r_mm = evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=1, pause_jellyfin_task=True, jellyfin=jf, apply_actions=True, now=30.0, lang=lang)
                self.assertEqual(r_mm["status"], STATUS_MANUAL_CONFIRM)
                mm_card = r_mm["cards"][0][1]
                self.assertEqual(mm_card["event_type"], "storage_identity_mismatch")
                self.assertEqual(mm_card["title"], exp_mismatch)
                self.assertTrue(any(line.startswith(exp_diffs) for line in mm_card["lines"]))

                # Restore exact original canary -> recovered card + trigger restoration text
                (media_d / ".mount_ok").unlink()
                saved.rename(media_d / ".mount_ok")
                r_rec = evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=1, pause_jellyfin_task=True, jellyfin=jf, apply_actions=True, now=40.0, lang=lang)
                self.assertEqual(r_rec["status"], STATUS_HEALTHY)
                rec_card = r_rec["cards"][0][1]
                self.assertEqual(rec_card["event_type"], "storage_recovered")
                self.assertEqual(rec_card["title"], exp_recovered)
                self.assertTrue(any(exp_triggers in line for line in rec_card["lines"]))

            # Real MediaSyncRuntime + real StorageGuard + real WebhookNotifier (mocked opener: 500 -> 204)
            class _FakeResp:
                def __init__(self, status: int) -> None:
                    self.status = status

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

            captured_payloads: list[dict] = []
            statuses = [500, 204]

            def _mock_open(req, timeout=10):
                body = req.data or b""
                if b"payload_json" in body:
                    marker = body.split(b'name="payload_json"\r\n\r\n', 1)[1]
                    raw_json = marker.split(b"\r\n--", 1)[0]
                    captured_payloads.append(json.loads(raw_json.decode("utf-8")))
                else:
                    captured_payloads.append(json.loads(body.decode("utf-8")))
                code = statuses.pop(0)
                if code >= 400:
                    raise urllib.error.HTTPError(req.full_url, code, "err", {}, io.BytesIO(b"{}"))
                return _FakeResp(code)

            s_de = SyncSettings(
                data_dir=str(data_d),
                media_dir=str(media_d),
                require_separate_device=False,
                state_file=str(root / "rt_de.json"),
                heartbeat_file=str(root / "rt_de.hb"),
                dry_run=False,
                lang="de",
                enable_scan_guard=True,
                scan_guard_stable_cycles=1,
                scan_guard_alerts_enabled=True,
                notify_webhook_url="https://discord.com/api/webhooks/1/synth",
                notify_format="discord",
                discord_card_style="classic",
            )
            rt_de = media_sync.MediaSyncRuntime(s_de, apply=True)
            with mock.patch("toolkit.notify._NO_REDIRECT_NO_PROXY_OPENER") as m_open:
                m_open.open.side_effect = _mock_open
                rt_de.run_cycle(force_all=True, now_epoch=500.0)
                saved_de = root / "media_canary_de"
                (media_d / ".mount_ok").rename(saved_de)
                sum_out = rt_de.run_cycle(force_all=True, now_epoch=510.0)
                self.assertEqual(sum_out["events"][0]["title"], "Speicherausfall — Scan-Schutz aktiv")
                self.assertNotIn("Storage Outage", sum_out["events"][0]["title"])
                self.assertTrue(any("notify: http_500" in e for e in sum_out["errors"]))
                self.assertNotIn("scan_guard:outage:510", rt_de.cards.export())

                # Within 60s retry backoff, repeated outage stays quiet until retry is due.
                sum_dup = rt_de.run_cycle(force_all=True, now_epoch=520.0)
                self.assertEqual(sum_dup["events"], [])
                self.assertEqual(len(captured_payloads), 1)
                emb_out = captured_payloads[0]["embeds"][0]
                self.assertEqual(emb_out["title"], "Speicherausfall — Scan-Schutz aktiv")
                self.assertTrue(any(f["name"] == "Ursache" for f in emb_out.get("fields", [])))

                # Recovery emits localized DE card with HTTP 204 and records dedup key
                saved_de.rename(media_d / ".mount_ok")
                sum_rec = rt_de.run_cycle(force_all=True, now_epoch=530.0)
                self.assertEqual(sum_rec["events"][0]["title"], "Speicher wiederhergestellt — Scan-Schutz aufgehoben")
                self.assertIn("scan_guard:recovered:510", rt_de.cards.export())
                self.assertEqual(captured_payloads[1]["embeds"][0]["title"], "Speicher wiederhergestellt — Scan-Schutz aufgehoben")

            # Disabled alerts & dry-run remain silent and side-effect-free for lang=de
            dry_st = root / "rt_de_dry.json"
            s_dry = SyncSettings(
                data_dir=str(data_d),
                media_dir=str(media_d),
                require_separate_device=False,
                state_file=str(dry_st),
                dry_run=True,
                lang="de",
                enable_scan_guard=True,
                scan_guard_alerts_enabled=True,
                notify_webhook_url="https://discord.com/api/webhooks/1/synth",
                notify_format="discord",
            )
            rt_dry = media_sync.MediaSyncRuntime(s_dry, apply=False)
            with mock.patch("toolkit.notify._NO_REDIRECT_NO_PROXY_OPENER") as m_open:
                rt_dry.run_cycle(force_all=True, now_epoch=600.0)
                m_open.open.assert_not_called()
            self.assertFalse(dry_st.exists())

    def test_delay_records_ignored_by_pipeline_and_polling(self) -> None:
        # Maps to Ref smoke_test.py::test_delay_records_ignored_by_pipeline_and_polling
        delay_rec = {
            "id": 999,
            "seriesId": 1,
            "episodeId": 11,
            "downloadId": None,
            "title": "Sample.Series.S01E01.1080p.BluRay.H264-UPGRADE",
            "status": "delay",
            "trackedDownloadState": None,
            "trackedDownloadStatus": None,
            "size": 5 * 1024**3,
            "sizeleft": 5 * 1024**3,
            "statusMessages": [],
            "series": {"id": 1, "title": "Sample Series", "tvdbId": 101},
            "episode": {"seasonNumber": 1, "episodeNumber": 1},
        }
        self.assertTrue(is_delayed_queue_record(delay_rec))
        self.assertEqual(classify_queue_record(delay_rec, first_seen={}, now=100.0, service="sonarr"), "delayed")

        qh = run_queue_healing_task(
            app_name="sonarr",
            client=_FakeSonarr([], []),
            queue_records=[delay_rec],
            first_seen={},
            breaker=RetryCircuitBreaker(),
            settings=SyncSettings(),
            now=100.0,
            apply_actions=True,
        )
        self.assertEqual(qh["proposals"], [])
        self.assertEqual(qh["applied"], [])

        tr = _FakeTransport()
        mgr = PipelineCardManager(tr, banners_enabled=False)
        res = mgr.sync(
            now_epoch=100.0,
            apply_actions=True,
            mount_ok=True,
            sab_queue={"queue": {"slots": []}},
            sonarr_queue=[delay_rec],
            radarr_queue=[],
        )
        self.assertEqual(res["active_count"], 0)
        self.assertEqual(mgr.export(), {})
        self.assertEqual(tr.posts, [])

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / ".mount_ok").write_text("ok\n", encoding="utf-8")
            s = SyncSettings(
                data_dir=td,
                media_dir=td,
                require_separate_device=False,
                state_file=str(Path(td) / "st.json"),
                sonarr_url="http://127.0.0.1:8989",
                sonarr_key="k-synth",
                dry_run=True,
            )
            rt = media_sync.MediaSyncRuntime(s, apply=False)
            rt.sonarr.queue = lambda **_kw: [delay_rec]  # type: ignore[method-assign]
            rt.sonarr.library = lambda *_a, **_kw: []  # type: ignore[method-assign]
            cyc_delay = rt.run_cycle(force_all=True, now_epoch=1000.0)
            self.assertFalse(cyc_delay["active_work"])
            self.assertEqual(cyc_delay["queue_issues"], [])

            # Positive control: real downloading entry marks active_work=True.
            active_rec = {**delay_rec, "downloadId": "nzo_1", "status": "downloading", "trackedDownloadState": "downloading"}
            rt.sonarr.queue = lambda **_kw: [active_rec]  # type: ignore[method-assign]
            cyc_active = rt.run_cycle(force_all=True, now_epoch=1010.0)
            self.assertTrue(cyc_active["active_work"])

    def test_progress_patches_capped_per_cycle(self) -> None:
        # Maps to Ref smoke_test.py::test_progress_patches_capped_per_cycle
        self.assertEqual(MAX_PROGRESS_PATCHES_PER_CYCLE, 2)
        tr = _FakeTransport()
        rad_q = [
            {
                "movieId": idx,
                "downloadId": f"nzo_m{idx}",
                "title": f"Movie.{idx}.1080p",
                "trackedDownloadState": "downloading",
                "trackedDownloadStatus": "ok",
                "movie": {"id": idx, "title": f"Movie {idx}", "year": 2020 + idx, "tmdbId": 1000 + idx, "images": []},
            }
            for idx in (1, 2, 3, 4)
        ]
        sab_slots = [
            {"nzo_id": f"nzo_m{idx}", "mb": "2048", "mbleft": "1024", "status": "Downloading", "filename": f"Movie.{idx}.1080p"}
            for idx in (1, 2, 3, 4)
        ]
        mgr = PipelineCardManager(tr, max_creates_per_cycle=5, banners_enabled=False)
        mgr.sync(
            now_epoch=100.0,
            apply_actions=True,
            mount_ok=True,
            sab_queue={"queue": {"kbpersec": "1024", "slots": sab_slots}},
            sonarr_queue=[],
            radarr_queue=rad_q,
        )
        for idx in (1, 2, 3, 4):
            mgr._cards[f"movie_{idx}"]["last_update"] = float(idx)
            sab_slots[idx - 1]["mbleft"] = "512"
        sab_slots[3]["status"] = "Paused"
        tr.edits.clear()
        r2 = mgr.sync(
            now_epoch=120.0,
            apply_actions=True,
            mount_ok=True,
            sab_queue={"queue": {"kbpersec": "1024", "slots": sab_slots}},
            sonarr_queue=[],
            radarr_queue=rad_q,
        )
        # Card 4 changed stage (downloading -> paused), bypassing the routine progress patch budget.
        self.assertEqual([e[0] for e in tr.edits], ["msg1", "msg2", "msg4"])
        self.assertTrue(any(a["key"] == "movie_3" and a["op"] == "deferred_patch_cap" for a in r2["actions"]))

        tr.edits.clear()
        mgr.sync(
            now_epoch=140.0,
            apply_actions=True,
            mount_ok=True,
            sab_queue={"queue": {"kbpersec": "1024", "slots": sab_slots}},
            sonarr_queue=[],
            radarr_queue=rad_q,
        )
        self.assertEqual([e[0] for e in tr.edits], ["msg3"])

    def test_dormant_tv_card_does_not_refresh_last_active_and_expires(self) -> None:
        # Maps to Ref test_overhaul.py::test_dormant_tv_card_does_not_refresh_last_active_and_expires
        old_ts = 1_700_000_000.0
        tr = _FakeTransport()
        son = _FakeSonarr(
            [{"id": 79, "title": "Sample Show", "tvdbId": 790, "tmdbId": 791, "images": [], "seasons": [{"seasonNumber": 1, "monitored": True}]}],
            [{"id": 1, "seasonNumber": 1, "episodeNumber": 1, "monitored": True, "hasFile": False, "airDateUtc": "2023-01-01T00:00:00Z"}],
        )
        jf = _FakeJellyfin(series=[{"Id": "jf-79", "Name": "Sample Show", "ProviderIds": {"Tvdb": "790"}}], eps=[])
        mgr = PipelineCardManager(tr, sonarr=son, jellyfin=jf, banners_enabled=False)
        mgr._cards["series_79_s1"] = {
            "message_id": "m79",
            "m_type": "tv",
            "id": 79,
            "season": 1,
            "title": "Sample Show",
            "tvdb_id": 790,
            "last_active": old_ts,
            "last_update": old_ts,
            "last_pct": 0,
            "last_verified_count": 0,
            "last_stage": "STAGE_SEARCHING",
        }
        mgr.sync(now_epoch=old_ts + 120.0, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
        self.assertEqual(mgr.export()["series_79_s1"]["last_active"], old_ts)

        # Within DORMANT_CARD_CHECK_INTERVAL_SEC with unchanged verified_count -> dormant_skip
        r_skip = mgr.sync(
            now_epoch=old_ts + 120.0 + (DORMANT_CARD_CHECK_INTERVAL_SEC - 10.0),
            apply_actions=True,
            mount_ok=True,
            sab_queue={"queue": {"slots": []}},
            sonarr_queue=[],
            radarr_queue=[],
        )
        self.assertTrue(any(a["op"] == "dormant_skip" for a in r_skip["actions"]))
        self.assertEqual(mgr.export()["series_79_s1"]["last_active"], old_ts)

        # After INACTIVE_CARD_EXPIRY_SEC -> expired and removed
        r_exp = mgr.sync(
            now_epoch=old_ts + INACTIVE_CARD_EXPIRY_SEC + 10.0,
            apply_actions=True,
            mount_ok=True,
            sab_queue={"queue": {"slots": []}},
            sonarr_queue=[],
            radarr_queue=[],
        )
        self.assertTrue(any(a["op"] == "expired" for a in r_exp["actions"]))
        self.assertNotIn("series_79_s1", mgr.export())

        # Positive progress case: verified episode increase breaks dormant_skip & refreshes last_active.
        son._episodes.append({"id": 2, "seasonNumber": 1, "episodeNumber": 2, "monitored": True, "hasFile": False, "airDateUtc": "2023-01-08T00:00:00Z"})
        mgr._cards["series_79_s1"] = {
            "message_id": "m79",
            "m_type": "tv",
            "id": 79,
            "season": 1,
            "title": "Sample Show",
            "tvdb_id": 790,
            "last_active": old_ts,
            "last_update": old_ts,
            "last_dormant_check": old_ts + 120.0,
            "last_pct": 0,
            "last_verified_count": 0,
            "last_stage": "STAGE_SEARCHING",
        }
        jf._eps = [
            {
                "ParentIndexNumber": 1,
                "IndexNumber": 1,
                "RunTimeTicks": 30_000_000_000,
                "MediaSources": [
                    {
                        "Size": 300_000_000,
                        "MediaStreams": [{"Type": "Video", "Width": 1920, "Height": 1080, "Codec": "h264"}],
                    }
                ],
            }
        ]
        mgr.sync(now_epoch=old_ts + 130.0, apply_actions=True, mount_ok=True, sab_queue={"queue": {"slots": []}}, sonarr_queue=[], radarr_queue=[])
        self.assertEqual(mgr.export()["series_79_s1"]["last_active"], old_ts + 130.0)
        self.assertEqual(mgr.export()["series_79_s1"]["last_verified_count"], 1)

    def test_formatters_en_de_and_themed_uniform_png_sizes(self) -> None:
        # Maps to Ref unit_test.py::test_formatters and smoke_test.py::test_themed_event_cards_render_to_uniform_png
        self.assertEqual(_format_duration_sec(3661), "1:01:01")
        self.assertEqual(_format_duration_sec(61), "1:01")
        self.assertEqual(_format_duration_sec(0), "0:00")
        self.assertEqual(_format_duration_sec(-3), "0:00")
        self.assertEqual(format_eta("0:00:00"), "")
        self.assertEqual(format_eta("-"), "")
        self.assertEqual(format_eta("01:02:03"), "01:02:03")

        self.assertEqual(format_size_mb(512, "en"), "512.0 MiB")
        self.assertEqual(format_size_mb(1024, "en"), "1.00 GiB")
        self.assertEqual(format_size_mb(1536, "en"), "1.50 GiB")
        self.assertEqual(format_size_mb(512, "de"), "512,0 MiB")
        self.assertEqual(format_size_mb(1024, "de"), "1,00 GiB")
        self.assertEqual(format_size_mb(1536, "de"), "1,50 GiB")

        self.assertEqual(render_progress_bar(50, length=12, style="slim"), "▰▰▰▰▰▰▱▱▱▱▱▱")
        self.assertEqual(render_progress_bar(0, length=12, style="slim"), "▱▱▱▱▱▱▱▱▱▱▱▱")
        self.assertEqual(render_progress_bar(120, length=12, style="slim"), "▰▰▰▰▰▰▰▰▰▰▰▰")

        if banners_available():
            from PIL import Image

            for lang in ("en", "de"):
                for png, expected_size in (
                    (render_media_banner(title="Sample Show · Season 1", quality="1080p", media_type="tv", lang=lang), MEDIA_BANNER_SIZE),
                    (render_storage_banner(used_pct=91.4, stage=2, lang=lang), STORAGE_BANNER_SIZE),
                    (render_status_banner(eyebrow="SYSTEM STATUS", title="Service unreachable", subtitle="Check API", severity="error", lang=lang), STATUS_BANNER_SIZE),
                ):
                    self.assertIsNotNone(png)
                    with Image.open(BytesIO(png)) as im:
                        self.assertEqual(im.format, "PNG")
                        self.assertEqual(im.size, expected_size)

    def test_clients_header_only_jellyfin_and_sonarr_delete_param_and_discord_hardening(self) -> None:
        # Maps to Ref test_overhaul.py::test_clients_header_only_jellyfin_and_sonarr_delete_param_and_discord_hardening
        jf = JellyfinApiClient("http://127.0.0.1:8096", "synth-jf-token")
        hdrs = jf._headers()
        self.assertEqual(hdrs.get("Authorization"), 'MediaBrowser Token="synth-jf-token"')
        self.assertTrue(all("api_key" not in k.lower() for k in hdrs))
        seen_jf_urls: list[str] = []
        with mock.patch.object(jf.http, "request", side_effect=lambda _m, u, **_kw: (seen_jf_urls.append(u) or (200, [], None))):
            jf.sessions()
        self.assertTrue(seen_jf_urls)
        self.assertNotIn("api_key=", seen_jf_urls[0])

        son = ArrApiClient("http://127.0.0.1:8989", "synth-son-key", service="sonarr")
        with mock.patch.object(son.http, "request", return_value=(200, {}, None)) as m_req:
            son.delete_series(9, delete_files=True, add_exclusion=True)
        self.assertEqual(m_req.call_args.args[0], "DELETE")
        self.assertTrue(m_req.call_args.args[1].endswith("/api/v3/series/9?deleteFiles=true&addImportListExclusion=true"))

        for style in ("modern", "classic"):
            for lang in ("en", "de"):
                payload = notify_mod.build_payload(
                    "Status @everyone",
                    ["line"],
                    severity="warn",
                    notify_format="discord",
                    lang=lang,
                    card_style=style,
                )
                self.assertEqual(payload["allowed_mentions"], {"parse": []})

        for bad_url in (
            "http://image.tmdb.org/x.jpg",
            "https://user:pass@image.tmdb.org/x.jpg",
            "https://[::1]/x.jpg",
            "https://192.168.1.10/x.jpg",
            "https://nas.local/x.jpg",
        ):
            self.assertEqual(validate_poster_url(bad_url), "", bad_url)


if __name__ == "__main__":
    unittest.main()
