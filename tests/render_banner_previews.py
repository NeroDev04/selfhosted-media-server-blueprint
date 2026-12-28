#!/usr/bin/env python3
"""Render authentic composite cinema-hero Discord banner comparisons & docs showcases.

Generates 100% original procedural synthetic poster & backdrop images in memory
(zero copyrighted artwork, zero real media/secrets, zero external requests) and
renders real PNGs via ``scripts/toolkit/sync_banners.py``.

Usage:
    python3 tests/render_banner_previews.py --out-dir ./banner-previews --docs-preview-dir ./docs/previews
"""

from __future__ import annotations

import argparse
from io import BytesIO
import json
from pathlib import Path
import sys
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from toolkit.sync_banners import (  # noqa: E402
    _find_font_path,
    render_media_banner,
    render_status_banner,
)
from toolkit.sync_live_cards import build_live_embed_payload  # noqa: E402


def _ui_font(size: int, bold: bool = False):
    p = _find_font_path(bold)
    if p:
        return ImageFont.truetype(p, size)
    return ImageFont.load_default(size=size)


def _make_synthetic_backdrop(seed: int = 0) -> bytes:
    """Create an original atmospheric mountain/horizon synthetic backdrop (no real artwork)."""
    w, h = 1280, 720
    img = Image.new("RGB", (w, h), (10, 18, 34))
    px = img.load()
    for y in range(h):
        t = y / max(1, h - 1)
        if seed % 2 == 0:
            r = int(12 + 22 * (1 - t) + 18 * t)
            g = int(28 + 64 * t * (1 - 0.35 * t))
            b = int(58 + 92 * (1 - 0.25 * t))
        else:
            r = int(32 + 48 * t * (1 - 0.3 * t))
            g = int(22 + 32 * (1 - t))
            b = int(66 + 86 * (1 - 0.4 * t))
        for x in range(w):
            px[x, y] = (min(255, r + (x * 16) // w), min(255, g + (x * 24) // w), min(255, b))
    draw = ImageDraw.Draw(img, "RGBA")
    # Soft glow orb (synthetic celestial light)
    orb = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(orb)
    cx = int(w * (0.76 if seed % 2 == 0 else 0.72))
    cy = int(h * 0.34)
    col = (56, 189, 248, 120) if seed % 2 == 0 else (196, 148, 255, 110)
    od.ellipse((cx - 190, cy - 190, cx + 190, cy + 190), fill=col)
    orb = orb.filter(ImageFilter.GaussianBlur(70))
    img = Image.alpha_composite(img.convert("RGBA"), orb)
    draw = ImageDraw.Draw(img, "RGBA")
    # Layered geometric silhouettes
    ridge1 = [(0, h), (0, 470), (220, 390), (470, 455), (760, 330), (1030, 415), (1280, 355), (1280, h)]
    ridge2 = [(0, h), (0, 560), (290, 490), (600, 545), (900, 465), (1180, 520), (1280, 485), (1280, h)]
    draw.polygon(ridge1, fill=(14, 24, 42, 210))
    draw.polygon(ridge2, fill=(8, 14, 24, 240))
    out = BytesIO()
    img.convert("RGB").save(out, format="PNG")
    return out.getvalue()


def _make_synthetic_poster(seed: int = 0) -> bytes:
    """Create an original geometric film poster placeholder (no real movie art)."""
    w, h = 400, 600
    img = Image.new("RGB", (w, h), (16, 26, 44))
    px = img.load()
    for y in range(h):
        t = y / max(1, h - 1)
        if seed % 2 == 0:
            col = (int(14 + 14 * t), int(48 + 74 * (1 - t)), int(82 + 86 * (1 - t)))
        else:
            col = (int(56 + 44 * (1 - t)), int(28 + 38 * t), int(98 + 64 * (1 - t)))
        for x in range(w):
            px[x, y] = col
    draw = ImageDraw.Draw(img, "RGBA")
    accent = (94, 234, 212, 220) if seed % 2 == 0 else (216, 180, 254, 220)
    # Stylized horizon rings & geometric mountains
    draw.ellipse((110, 140, 290, 320), outline=accent, width=6)
    draw.ellipse((145, 175, 255, 285), fill=(255, 255, 255, 34))
    draw.polygon([(0, h), (0, 420), (120, 330), (240, 405), (340, 315), (400, 375), (400, h)], fill=(12, 18, 30, 235))
    draw.polygon([(0, h), (0, 490), (160, 430), (310, 470), (400, 435), (400, h)], fill=(8, 12, 22, 245))
    f_tag = _ui_font(20, True)
    draw.text((w // 2, 512), "SYNTHETIC", fill=(226, 232, 240, 230), font=f_tag, anchor="mm")
    draw.text((w // 2, 540), "ARTWORK", fill=(148, 163, 184, 210), font=_ui_font(15, False), anchor="mm")
    out = BytesIO()
    img.convert("RGB").save(out, format="PNG")
    return out.getvalue()


def _draw_caption_with_bars(draw: ImageDraw.ImageDraw, x: int, y: int, text: str, font) -> None:
    """Render native Discord caption lines, drawing crisp mini rectangles for ▰/▱ glyphs."""
    cx = x
    if set(text) <= {"▰", "▱"} and text:
        for ch in text:
            col = (56, 189, 248, 255) if ch == "▰" else (78, 80, 88, 255)
            draw.rounded_rectangle((cx, y + 4, cx + 11, y + 12), radius=2, fill=col)
            cx += 13
        return
    draw.text((cx, y), text, fill=(219, 222, 225, 255), font=font, anchor="lt")


def _embed_card(banner_png: bytes, embed: dict[str, Any]) -> Image.Image:
    """Wrap a rendered hero PNG in authentic Discord embed order:
    author -> blue title -> description -> inline/full fields -> bottom hero image -> footer.
    """
    pad = 16
    b_im = Image.open(BytesIO(banner_png)).convert("RGBA")
    max_bw = 620
    scale = max_bw / b_im.width
    bw, bh = max_bw, int(round(b_im.height * scale))
    b_scaled = b_im.resize((bw, bh), Image.Resampling.LANCZOS)

    f_auth = _ui_font(13, True)
    f_title = _ui_font(18, True)
    f_cap = _ui_font(14, False)
    f_fk = _ui_font(13, True)
    f_fv = _ui_font(14, False)
    f_foot = _ui_font(13, False)

    author = (embed.get("author") or {}).get("name") or ""
    title = embed.get("title") or ""
    desc = embed.get("description") or ""
    fields = embed.get("fields") or []
    footer = (embed.get("footer") or {}).get("text") or ""

    # Compute exact stacked height
    h_acc = pad
    if author:
        h_acc += 22
    if title:
        h_acc += 28
    desc_rows: list[tuple[str, int]] = []
    if desc:
        for para_idx, para in enumerate(desc.split("\n\n")):
            if para_idx > 0:
                desc_rows.append(("", 10))
            for ln in para.splitlines():
                desc_rows.append((ln.replace("**", "").replace("`", ""), 20))
        h_acc += sum(step for _, step in desc_rows) + 10

    inline_fields = [f for f in fields if f.get("inline")]
    full_fields = [f for f in fields if not f.get("inline")]
    if inline_fields:
        h_acc += 46
    for _ in full_fields:
        h_acc += 46
    h_acc += bh + 12  # bottom hero banner
    h_acc += 28 + pad  # footer

    cw = bw + pad * 2 + 4
    card = Image.new("RGBA", (cw, h_acc), (43, 45, 49, 255))
    draw = ImageDraw.Draw(card)
    color_int = int(embed.get("color", 0x8292A8))
    accent = (color_int >> 16 & 255, color_int >> 8 & 255, color_int & 255, 255)
    draw.rectangle((0, 0, 5, h_acc), fill=accent)

    cy = pad
    if author:
        draw.text((pad + 4, cy), author, fill=(242, 243, 245, 255), font=f_auth, anchor="lt")
        cy += 22
    if title:
        draw.text((pad + 4, cy), title, fill=(0, 168, 252, 255), font=f_title, anchor="lt")
        cy += 28
    for txt, step in desc_rows:
        if txt:
            _draw_caption_with_bars(draw, pad + 4, cy, txt, f_cap)
        cy += step
    if desc_rows:
        cy += 10
    if inline_fields:
        col_w = bw // max(1, min(3, len(inline_fields)))
        for idx, f in enumerate(inline_fields[:3]):
            fx = pad + 4 + idx * col_w
            draw.text((fx, cy), str(f["name"]), fill=(181, 186, 193, 255), font=f_fk, anchor="lt")
            draw.text((fx, cy + 18), str(f["value"]), fill=(226, 232, 240, 255), font=f_fv, anchor="lt")
        cy += 46
    for f in full_fields:
        draw.text((pad + 4, cy), str(f["name"]), fill=(181, 186, 193, 255), font=f_fk, anchor="lt")
        draw.text((pad + 4, cy + 18), str(f["value"]), fill=(226, 232, 240, 255), font=f_fv, anchor="lt")
        cy += 46

    card.alpha_composite(b_scaled, (pad + 4, cy))
    cy += bh + 12
    draw.text((pad + 4, cy + 4), footer, fill=(148, 155, 164, 255), font=f_foot, anchor="lt")
    return card


def _build_sheet(lang: str, poster_a: bytes, backdrop_a: bytes, poster_b: bytes, backdrop_b: bytes) -> tuple[Image.Image, Image.Image]:
    is_de = lang == "de"
    cases: list[dict[str, Any]] = [
        {
            "label": "Film · Download mit Poster & Backdrop" if is_de else "Movie · Downloading with poster & backdrop",
            "png": render_media_banner(
                title="Example Documentary (2025)",
                quality="1080p / HEVC",
                media_type="movie",
                lang=lang,
                poster_bytes=poster_a,
                backdrop_bytes=backdrop_a,
            ),
            "meta": build_live_embed_payload(
                title="Example Documentary (2025)",
                stage="Downloading",
                progress_pct=64.0,
                size_mb=2048.0,
                mbleft=737.28,
                speed_kbs=25088.0,
                eta="0:12:30",
                quality="1080p / HEVC",
                media_type="movie",
                lang=lang,
                card_style="modern",
                has_banner=True,
            )["embeds"][0],
        },
        {
            "label": "Serie · Staffel 7 · Import läuft (Poster & Backdrop)" if is_de else "Series · Season 7 · Importing (poster & backdrop)",
            "png": render_media_banner(
                title="Alpine Archive · Staffel 7" if is_de else "Alpine Archive · Season 7",
                quality="1080p / H.264",
                media_type="tv",
                lang=lang,
                poster_bytes=poster_b,
                backdrop_bytes=backdrop_b,
            ),
            "meta": build_live_embed_payload(
                title="Alpine Archive · Staffel 7" if is_de else "Alpine Archive · Season 7",
                stage="Importing",
                progress_pct=100.0,
                size_mb=1480.0,
                mbleft=0.0,
                quality="1080p / H.264",
                media_type="tv",
                lang=lang,
                card_style="modern",
                has_banner=True,
            )["embeds"][0],
        },
        {
            "label": "Abgeschlossen · Ohne Artwork (Ambient-Fallback)" if is_de else "Completed · No artwork (ambient fallback)",
            "png": render_media_banner(
                title="The Remarkably Extended Synthetic Documentary Series About Historical Cartography (2025)",
                quality="2160p / Dolby Vision / HEVC",
                media_type="movie",
                lang=lang,
            ),
            "meta": build_live_embed_payload(
                title="The Remarkably Extended Synthetic Documentary (2025)",
                stage="Completed",
                progress_pct=100.0,
                size_mb=4620.0,
                quality="2160p / Dolby Vision / HEVC",
                media_type="movie",
                detail="Im Medienserver verfügbar." if is_de else "Available in media server.",
                lang=lang,
                card_style="modern",
                has_banner=True,
            )["embeds"][0],
        },
        {
            "label": "Fehler · Import blockiert (Fallback-Banner)" if is_de else "Failed · Import blocked (fallback banner)",
            "png": render_media_banner(
                title="Signal Drift (2025)",
                quality="1080p / HEVC",
                media_type="movie",
                lang=lang,
            ),
            "meta": build_live_embed_payload(
                title="Signal Drift (2025)",
                stage="Failed",
                progress_pct=0.0,
                quality="1080p / HEVC",
                media_type="movie",
                detail="Import fehlgeschlagen oder blockiert." if is_de else "Import failed or blocked.",
                lang=lang,
                card_style="modern",
                has_banner=True,
            )["embeds"][0],
        },
        {
            "label": "Unbekannt · API nicht erreichbar" if is_de else "Unknown · API unavailable",
            "png": render_media_banner(
                title="Northern Lights Study (2023)",
                media_type="movie",
                lang=lang,
            ),
            "meta": build_live_embed_payload(
                title="Northern Lights Study (2023)",
                stage="Unknown",
                progress_pct=64.0,
                media_type="movie",
                detail="Warteschlangen-API nicht erreichbar." if is_de else "Queue API unavailable.",
                lang=lang,
                card_style="modern",
                has_banner=True,
            )["embeds"][0],
        },
        {
            "label": "Status-/System-Banner (Fehler)" if is_de else "Status / System banner (error)",
            "png": render_status_banner(
                eyebrow="SYSTEMSTATUS" if is_de else "SYSTEM STATUS",
                title="Radarr-Import fehlgeschlagen" if is_de else "Radarr Import Failed",
                subtitle="Import blockiert · lokalen Container-Status und Warteschlange prüfen" if is_de else "Import blocked · verify local container health and queue status",
                severity="error",
                lang=lang,
            ),
            "meta": {
                "title": "Radarr-Import fehlgeschlagen" if is_de else "Radarr Import Failed",
                "description": (
                    "**Suche oder Import blockiert**\nBitte lokalen Container-Status prüfen."
                    if is_de
                    else "**Import blocked**\nPlease verify local container health."
                ),
                "color": 0xF05264,
                "footer": {"text": f"media-sync  ·  {'Status-Hinweis' if is_de else 'Status Notice'}"},
            },
        },
    ]

    # Showcase 2x3 grid (compact docs/previews/discord-cards-{en,de}.png)
    cards = [(c["label"], _embed_card(c["png"], c["meta"])) for c in cases]

    cols, pad_x, pad_y, gap_x, gap_y = 2, 26, 24, 22, 22
    cw = max(im.width for _, im in cards)
    row_hs = [
        max(cards[i][1].height, cards[i + 1][1].height if i + 1 < len(cards) else 0) + 24
        for i in range(0, len(cards), 2)
    ]
    sw = pad_x * 2 + cw * cols + gap_x
    header_h = 66
    sh = pad_y * 2 + header_h + sum(row_hs) + gap_y * (len(row_hs) - 1)
    sheet = Image.new("RGBA", (sw, sh), (30, 31, 34, 255))
    draw = ImageDraw.Draw(sheet)
    title_t = "Discord Cinema-Banner – modern (DE, synthetische Daten)" if is_de else "Discord Cinema Banners – modern (EN, synthetic fixtures)"
    sub_t = "Echte 960×268- / 960×172-PNGs via attachment://hero.png · Classic-Modus unverändert · 0 externe Requests" if is_de else "Real 960×268 / 960×172 PNGs via attachment://hero.png · Classic mode unchanged · 0 external requests"
    draw.text((pad_x, pad_y), title_t, fill=(242, 243, 245, 255), font=_ui_font(22, True), anchor="lt")
    draw.text((pad_x, pad_y + 32), sub_t, fill=(148, 155, 164, 255), font=_ui_font(14, False), anchor="lt")

    ry = pad_y + header_h
    for r_idx in range(0, len(cards), 2):
        for c_idx in range(2):
            idx = r_idx + c_idx
            if idx >= len(cards):
                continue
            lbl, im = cards[idx]
            rx = pad_x + c_idx * (cw + gap_x)
            draw.text((rx + 2, ry), lbl.upper(), fill=(94, 234, 212, 255), font=_ui_font(12, True), anchor="lt")
            sheet.alpha_composite(im, (rx, ry + 20))
        ry += row_hs[r_idx // 2] + gap_y

    # Raw hero banner strip (full 1:1 960px resolution inspection)
    strip_h = 268 + 172 + 72
    raw_strip = Image.new("RGBA", (960 + 40, strip_h), (24, 25, 28, 255))
    raw_strip.alpha_composite(Image.open(BytesIO(cases[0]["png"])).convert("RGBA"), (20, 20))
    raw_strip.alpha_composite(Image.open(BytesIO(cases[5]["png"])).convert("RGBA"), (20, 20 + 268 + 20))
    return sheet.convert("RGB"), raw_strip.convert("RGB")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render synthetic composite cinema banner previews.")
    parser.add_argument("--out-dir", type=Path, default=Path("banner-previews"))
    parser.add_argument("--docs-preview-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    if args.docs_preview_dir:
        args.docs_preview_dir.mkdir(parents=True, exist_ok=True)

    poster_a = _make_synthetic_poster(0)
    backdrop_a = _make_synthetic_backdrop(0)
    poster_b = _make_synthetic_poster(1)
    backdrop_b = _make_synthetic_backdrop(1)

    files: list[dict[str, Any]] = []
    for lang in ("en", "de"):
        sheet, strip = _build_sheet(lang, poster_a, backdrop_a, poster_b, backdrop_b)
        target = args.docs_preview_dir or args.out_dir
        sh_path = target / f"discord-cards-{lang}.png"
        sheet.save(sh_path, format="PNG", optimize=True)
        files.append({"file": sh_path.name, "bytes": sh_path.stat().st_size})
        st_path = args.out_dir / f"cinema_banner_raw_1to1_{lang}.png"
        strip.save(st_path, format="PNG", optimize=True)
        files.append({"file": st_path.name, "bytes": st_path.stat().st_size})
        if args.docs_preview_dir:
            sheet.save(args.out_dir / f"discord-cards-{lang}.png", format="PNG", optimize=True)

    (args.out_dir / "banner_previews_report.json").write_text(json.dumps({"ok": True, "files": files}, indent=2) + "\n", encoding="utf-8")
    print(f"BANNER_PREVIEWS_OK files={len(files)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
