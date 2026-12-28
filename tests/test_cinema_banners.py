"""Isolated tests for optional composite cinema-hero PNG banners & multipart Discord delivery.

Uses 100% synthetic generated images and an in-process loopback mock webhook server.
Zero external network calls, zero real Discord sends, zero copyrighted artwork.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from test_live_cards import _MockDiscordState, _start_mock_discord  # noqa: E402
from toolkit.notify import WebhookNotifier  # noqa: E402
from toolkit.sync_banners import (  # noqa: E402
    BANNER_FILENAME,
    MEDIA_BANNER_SIZE,
    STATUS_BANNER_SIZE,
    banners_available,
    encode_multipart_payload,
    fetch_safe_artwork_bytes,
    render_media_banner,
    render_status_banner,
)
from toolkit.sync_live_cards import (  # noqa: E402
    DiscordLiveTransport,
    LiveCardManager,
    build_live_embed_payload,
    build_panorama_embed_payload,
    slots_to_card_items,
)


def _synth_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height), rgb)
    draw = ImageDraw.Draw(img)
    draw.ellipse((width // 4, height // 4, width * 3 // 4, height * 3 // 4), fill=(255, 255, 255))
    out = BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


@unittest.skipUnless(banners_available(), "Optional Pillow dependency not installed")
class TestCinemaBanners(unittest.TestCase):
    def test_render_media_and_status_banners_with_and_without_artwork_and_long_titles(self) -> None:
        from PIL import Image

        poster = _synth_png(300, 450, (24, 92, 128))
        backdrop = _synth_png(1280, 720, (16, 48, 72))

        for lang in ("en", "de"):
            for stage, q, use_art in [
                ("Downloading", "1080p / HEVC", True),
                ("Importing", "1080p / H.264", True),
                ("Completed", "2160p / HDR / HEVC", False),
                ("Failed", "", False),
                ("Unknown", "720p", False),
            ]:
                with self.subTest(lang=lang, stage=stage, art=use_art):
                    raw = render_media_banner(
                        title="Alpine Archive S01E03" if stage == "Importing" else "The Remarkably Extended Synthetic Documentary Series About Historical Navigation (2025)",
                        quality=q,
                        media_type="tv" if stage == "Importing" else "movie",
                        lang=lang,
                        poster_bytes=poster if use_art else None,
                        backdrop_bytes=backdrop if use_art else None,
                    )
                    self.assertIsNotNone(raw)
                    assert raw is not None
                    self.assertEqual(raw[:8], b"\x89PNG\r\n\x1a\n")
                    with Image.open(BytesIO(raw)) as im:
                        self.assertEqual(im.size, MEDIA_BANNER_SIZE)

        st_raw = render_status_banner(
            eyebrow="SYSTEM STATUS",
            title="Radarr Import Failed token=SECRET_VAL",
            subtitle="Check local queue safely",
            severity="error",
            lang="de",
        )
        self.assertIsNotNone(st_raw)
        assert st_raw is not None
        with Image.open(BytesIO(st_raw)) as im:
            self.assertEqual(im.size, STATUS_BANNER_SIZE)

        # Invalid/corrupt artwork bytes safely fall back to ambient glow banner
        fb_raw = render_media_banner(
            title="Fallback Test",
            poster_bytes=b"not-a-valid-image",
            backdrop_bytes=b"<html>oops</html>",
        )
        self.assertIsNotNone(fb_raw)
        assert fb_raw is not None
        self.assertEqual(fb_raw[:8], b"\x89PNG\r\n\x1a\n")

    def test_decompression_bomb_and_multipart_encoder_sanitization(self) -> None:
        # Reject huge image header (>12 MP) without decoding
        from toolkit import sync_banners as sb

        with mock.patch.object(sb, "MAX_IMAGE_PIXELS", 100):
            small_png = _synth_png(40, 40, (10, 20, 30))  # 1600 px > 100 px cap
            self.assertIsNone(sb._open_validated_image(small_png))

        body, ctype = encode_multipart_payload(
            {"embeds": [], "allowed_mentions": {"parse": []}},
            filename="../../evil name?.png",
            image_bytes=b"\x89PNGtest",
        )
        self.assertIn("multipart/form-data; boundary=", ctype)
        self.assertIn(b'name="payload_json"', body)
        self.assertIn(b'name="files[0]"', body)
        self.assertNotIn(b"..", body)

    def test_multipart_post_patch_keep_hero_fallback_and_classic_unchanged(self) -> None:
        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            poster = _synth_png(300, 450, (30, 88, 120))
            backdrop = _synth_png(1280, 720, (18, 40, 72))

            # 1. Modern mode: POST static hero.png once -> progress/ETA/stage PATCHes reuse attachment via keep_hero=True!
            mgr = LiveCardManager(
                DiscordLiveTransport(url, allow_loopback_http=True),
                min_edit_sec=10.0,
                card_style="modern",
                lang="de",
                minimize_data=True,
                banners_enabled=True,
            )
            item1 = {
                "key": "sab:m1",
                "title": "Example Documentary (2025)",
                "stage": "Downloading",
                "progress_pct": 64.0,
                "size_mb": 2048.0,
                "mbleft": 737.28,
                "speed_kbs": 25088.0,
                "eta": "0:12:30",
                "quality": "1080p / HEVC",
                "media_type": "movie",
                "poster_bytes": poster,
                "backdrop_bytes": backdrop,
            }
            r1 = mgr.sync([item1], now=100.0, apply_actions=True)
            self.assertTrue(r1["ok"])
            self.assertEqual(len(state.multipart_calls), 1)
            method, path, pj, fb = state.multipart_calls[0]
            self.assertEqual(method, "POST")
            self.assertIn("wait=true", path)
            self.assertEqual(fb[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(pj["allowed_mentions"], {"parse": []})
            emb1 = pj["embeds"][0]
            # Exact original order: author -> title -> description -> inline metrics -> bottom image -> footer
            self.assertEqual(emb1["author"]["name"], "media-sync  ·  Download läuft")
            self.assertEqual(emb1["title"], "Example Documentary (2025)")
            self.assertEqual(emb1["image"]["url"], f"attachment://{BANNER_FILENAME}")
            self.assertNotIn("thumbnail", emb1)
            self.assertIn("Film  ·  1080p  ·  HEVC", emb1["description"])
            self.assertIn("\n\n**64 %**\n", emb1["description"])
            self.assertIn("▰" * 10 + "▱" * 6, emb1["description"])
            self.assertNotIn("`", emb1["description"])
            self.assertEqual(
                [(f["name"], f["inline"]) for f in emb1["fields"]],
                [("Download", True), ("Tempo", True), ("Restzeit", True)],
            )
            self.assertIn("1,28 / 2,00 GiB", emb1["fields"][0]["value"])
            self.assertEqual(emb1["fields"][1]["value"], "24,5 MiB/s")
            self.assertEqual(emb1["fields"][2]["value"], "0:12:30")
            self.assertEqual(pj["attachments"][0]["filename"], BANNER_FILENAME)
            self.assertIn("Example Documentary", pj["attachments"][0]["description"])

            # Pure progress + speed + ETA edit -> keep_hero JSON PATCH (ZERO PNG re-render / re-upload!)
            item1_prog = {**item1, "progress_pct": 82.0, "mbleft": 368.64, "speed_kbs": 31744.0, "eta": "0:06:15"}
            with mock.patch("toolkit.sync_live_cards.render_media_banner") as render_spy:
                r2 = mgr.sync([item1_prog], now=120.0, apply_actions=True)
                self.assertEqual(render_spy.call_count, 0)
            self.assertEqual(r2["actions"][0]["op"], "edit")
            self.assertEqual(len(state.multipart_calls), 1)
            self.assertEqual(state.calls[-1][0], "PATCH")
            emb2 = state.calls[-1][2]["embeds"][0]
            self.assertEqual(emb2["image"]["url"], f"attachment://{BANNER_FILENAME}")
            self.assertIn("**82 %**", emb2["description"])
            self.assertIn("1,64 / 2,00 GiB", emb2["fields"][0]["value"])
            self.assertEqual(emb2["fields"][1]["value"], "31,0 MiB/s")
            self.assertEqual(emb2["fields"][2]["value"], "0:06:15")

            # Stage change Downloading -> Importing -> STILL keep_hero JSON PATCH (static banner unchanged!)
            item1_imp = {**item1_prog, "stage": "Importing", "progress_pct": 100.0, "mbleft": 0.0, "speed_kbs": 0.0, "eta": ""}
            with mock.patch("toolkit.sync_live_cards.render_media_banner") as render_spy:
                r3 = mgr.sync([item1_imp], now=135.0, apply_actions=True)
                self.assertEqual(render_spy.call_count, 0)
            self.assertEqual(r3["actions"][0]["op"], "edit")
            self.assertEqual(len(state.multipart_calls), 1)
            self.assertEqual(state.calls[-1][2]["embeds"][0]["author"]["name"], "media-sync  ·  Import läuft")

            # Static metadata change (quality 1080p -> 2160p) -> fresh multipart PATCH replaces hero.png!
            item1_4k = {**item1_imp, "quality": "2160p / HDR / HEVC"}
            r3b = mgr.sync([item1_4k], now=150.0, apply_actions=True)
            self.assertEqual(r3b["actions"][0]["op"], "edit")
            self.assertEqual(len(state.multipart_calls), 2)
            self.assertEqual(state.multipart_calls[1][0], "PATCH")

            # HTTP 400 on multipart -> graceful single fallback to text-only JSON with attachments: []
            state.return_400_on_multipart_once = True
            item1_dv = {**item1_4k, "quality": "2160p / Dolby Vision / HEVC"}
            r4 = mgr.sync([item1_dv], now=190.0, apply_actions=True)
            self.assertTrue(r4["ok"])
            fb_call = state.calls[-1]
            self.assertEqual(fb_call[0], "PATCH")
            self.assertEqual(fb_call[2]["attachments"], [])
            self.assertNotIn("image", fb_call[2]["embeds"][0])

            # 2. Classic mode: ZERO multipart uploads, ZERO image attachment, unchanged plain block layout
            mp_before = len(state.multipart_calls)
            mgr_cls = LiveCardManager(
                DiscordLiveTransport(url, allow_loopback_http=True),
                min_edit_sec=10.0,
                card_style="classic",
                lang="en",
            )
            self.assertFalse(mgr_cls.banners_enabled)
            r_cls = mgr_cls.sync([item1], now=200.0, apply_actions=True)
            self.assertTrue(r_cls["ok"])
            self.assertEqual(len(state.multipart_calls), mp_before)
            self.assertNotIn("image", state.calls[-1][2]["embeds"][0])
            self.assertIn("█", state.calls[-1][2]["embeds"][0]["description"])
            self.assertEqual([f["name"] for f in state.calls[-1][2]["embeds"][0]["fields"]], ["Stage", "ETA", "Format"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_webhook_notifier_banner_modern_only_and_fallback_when_pillow_absent(self) -> None:
        state = _MockDiscordState()
        srv, url = _start_mock_discord(state)
        try:
            st_png = render_status_banner(
                eyebrow="QUEUE",
                title="Radarr Import Failed",
                subtitle="Check local queue",
                severity="error",
                lang="en",
            )
            assert st_png is not None

            # modern sends multipart hero.png
            n_mod = WebhookNotifier(url, notify_format="discord", source="media-sync", card_style="modern")
            self.assertEqual(
                n_mod.send("Radarr Import Failed", ["Service: radarr", "Reason: Blocked"], severity="error", banner_bytes=st_png),
                (True, "sent"),
            )
            self.assertEqual(len(state.multipart_calls), 1)
            self.assertEqual(state.multipart_calls[0][2]["embeds"][0]["image"]["url"], f"attachment://{BANNER_FILENAME}")

            # classic ignores banner_bytes completely (zero multipart)
            n_cls = WebhookNotifier(url, notify_format="discord", source="media-sync", card_style="classic")
            self.assertEqual(
                n_cls.send("Radarr Import Failed", ["Service: radarr"], severity="error", banner_bytes=st_png),
                (True, "sent"),
            )
            self.assertEqual(len(state.multipart_calls), 1)
            self.assertNotIn("image", state.calls[-1][2]["embeds"][0])

            # 400 rejection falls back cleanly to JSON embed
            state.return_400_on_multipart_once = True
            self.assertEqual(
                n_mod.send("Fallback Test", ["Service: sonarr"], severity="warn", banner_bytes=st_png),
                (True, "sent"),
            )
            self.assertNotIn("image", state.calls[-1][2]["embeds"][0])
        finally:
            srv.shutdown()
            srv.server_close()

        # Pillow absent -> graceful fallback to text-only embed, no crash
        with mock.patch("toolkit.sync_live_cards.banners_available", return_value=False):
            mgr_no_pil = LiveCardManager(DiscordLiveTransport("https://discord.com/api/webhooks/1/tok"), card_style="modern")
            self.assertFalse(mgr_no_pil.banners_enabled)

        # Panorama with has_banner=True omits duplicate author/title/thumbnail
        pano = build_panorama_embed_payload(
            [{"title": "Doc One (2025)", "stage": "Downloading", "progress_pct": 64.0, "size_mb": 2048.0}],
            lang="de",
            card_style="modern",
            has_banner=True,
        )["embeds"][0]
        self.assertEqual(pano["image"]["url"], f"attachment://{BANNER_FILENAME}")
        self.assertNotIn("title", pano)
        self.assertNotIn("author", pano)
        self.assertNotIn("thumbnail", pano)

        # Original "Title · Staffel N" split parity + single dot-joined quality pill
        from toolkit.sync_banners import _parse_title_and_subtitle, _quality_pills

        self.assertEqual(
            _parse_title_and_subtitle("Alpine Archive · Staffel 7", "tv", "de"),
            ("tv", "Alpine Archive", "Staffel 7"),
        )
        self.assertEqual(_quality_pills("1080p / H.264"), ["1080p · H.264"])

        # has_banner=True in classic is ignored safely
        live_cls = build_live_embed_payload(title="X", stage="Downloading", progress_pct=50.0, card_style="classic", has_banner=True)["embeds"][0]
        self.assertNotIn("image", live_cls)

    def test_fetch_safe_artwork_guards_ssrf_redirect_type_and_size(self) -> None:
        # Reject disallowed host, http://, private DNS, embedded creds
        pub_dns = lambda _h: ["93.184.216.34"]  # noqa: E731
        priv_dns = lambda _h: ["127.0.0.1"]  # noqa: E731
        allow = frozenset({"images.tmdb.org"})
        self.assertIsNone(fetch_safe_artwork_bytes("http://images.tmdb.org/p.png", allowed_hosts=allow, resolver_fn=pub_dns))
        self.assertIsNone(fetch_safe_artwork_bytes("https://evil.example/p.png", allowed_hosts=allow, resolver_fn=pub_dns))
        self.assertIsNone(fetch_safe_artwork_bytes("https://images.tmdb.org/p.png", allowed_hosts=allow, resolver_fn=priv_dns))
        self.assertIsNone(fetch_safe_artwork_bytes("https://user:pass@images.tmdb.org/p.png", allowed_hosts=allow, resolver_fn=pub_dns))

        # minimize_data=True leaves backdrop_url and poster_url empty (zero network calls)
        items = slots_to_card_items(
            {
                "slots": [
                    {
                        "nzo_id": "n1",
                        "filename": "Sample.Film.2025.1080p",
                        "percentage": "50",
                        "poster_url": "https://images.tmdb.org/p.png",
                        "backdrop_url": "https://images.tmdb.org/b.png",
                    }
                ]
            },
            minimize_data=True,
        )
        self.assertEqual(items[0]["poster_url"], "")
        self.assertEqual(items[0]["backdrop_url"], "")


if __name__ == "__main__":
    unittest.main()
