"""Optional composite cinema-hero PNG banners for modern Discord embeds.

Design & safety guarantees:
  - Strictly optional: requires Pillow (`requirements-banners.txt` /
    `INSTALL_BANNERS=true`). When unavailable, all render functions return
    ``None`` and callers transparently fall back to text-only embeds.
  - Classic mode (`DISCORD_CARD_STYLE=classic`) never invokes this module.
  - Zero private branding, URLs, host values, or bundled copyrighted artwork.
  - Artwork fetching is opt-in only (never runs when ``minimize_data=True``),
    requires allowlisted public ``https://`` hosts with public-IP DNS check,
    refuses HTTP redirects, enforces strict timeout (5s) and size (5 MiB) caps,
    and rejects non-image payloads or decompression bombs (> 12 MP).
  - Stdlib-only RFC 7578 ``multipart/form-data`` encoder (no ``urllib3`` needed).
"""

from __future__ import annotations

import datetime
from functools import lru_cache
import hashlib
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import re
import secrets
from typing import Any, Callable, Optional
import urllib.error
import urllib.request

from .http_client import sanitize_text

BANNER_FILENAME = "hero.png"
BANNER_MIME = "image/png"

MEDIA_BANNER_SIZE: tuple[int, int] = (960, 268)
STORAGE_BANNER_SIZE: tuple[int, int] = (960, 200)
STATUS_BANNER_SIZE: tuple[int, int] = (960, 172)
POSTER_SIZE: tuple[int, int] = (150, 222)

BG_HEX = "#0d1118"
WHITE_HEX = "#ffffff"
TEXT_HEX = "#e2e8f0"
MUTED_HEX = "#94a3b8"
SUB_HEX = "#cbd5e1"

MAX_IMAGE_PIXELS = 12_000_000
MAX_ARTWORK_BYTES = 5 * 1024 * 1024
ARTWORK_TIMEOUT_SEC = 5.0
_ALLOWED_IMAGE_FORMATS: frozenset[str] = frozenset({"PNG", "JPEG", "WEBP"})

_RE_SEASON_EP = re.compile(r"\bS(\d{1,2})\s*E(\d{1,3})\b", re.IGNORECASE)
_RE_SEASON_ONLY = re.compile(r"\b(?:Season|Staffel)\s+(\d{1,2})\b", re.IGNORECASE)

_CATEGORY_LABELS: dict[str, dict[str, str]] = {
    "en": {"movie": "MEDIA SYNC  ·  MOVIE", "tv": "MEDIA SYNC  ·  SERIES", "media": "MEDIA SYNC  ·  MEDIA"},
    "de": {"movie": "MEDIA SYNC  ·  FILM", "tv": "MEDIA SYNC  ·  SERIE", "media": "MEDIA SYNC  ·  MEDIUM"},
}

_STATUS_PILL_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "downloading": "DOWNLOADING",
        "queued": "QUEUED",
        "pending": "PENDING",
        "paused": "PAUSED",
        "importing": "IMPORTING",
        "indexing": "INDEXING",
        "completed": "READY",
        "failed": "FAILED",
        "unknown": "UNKNOWN",
        "ok": "OK",
        "info": "INFO",
        "warn": "WARNING",
        "error": "ACTION NEEDED",
    },
    "de": {
        "downloading": "DOWNLOAD LÄUFT",
        "queued": "WARTESCHLANGE",
        "pending": "AUSSTEHEND",
        "paused": "PAUSIERT",
        "importing": "IMPORT LÄUFT",
        "indexing": "INDIZIERUNG",
        "completed": "BEREIT",
        "failed": "FEHLGESCHLAGEN",
        "unknown": "UNBEKANNT",
        "ok": "OK",
        "info": "INFO",
        "warn": "WARNUNG",
        "error": "PRÜFUNG NÖTIG",
    },
}

_BANNER_ACCENTS: dict[str, str] = {
    "downloading": "#22c5dc",
    "queued": "#8292a8",
    "pending": "#8292a8",
    "paused": "#f89544",
    "importing": "#a78bfa",
    "indexing": "#f5c451",
    "completed": "#25c58c",
    "failed": "#f05264",
    "unknown": "#8292a8",
    "ok": "#25c58c",
    "info": "#22c5dc",
    "warn": "#f89544",
    "error": "#f05264",
}


def banners_available() -> bool:
    """Return True when the optional Pillow dependency can be imported."""
    return importlib.util.find_spec("PIL") is not None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so artwork fetches cannot pivot to internal targets."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _hex_rgb(value: str) -> tuple[int, int, int]:
    clean = value.lstrip("#")
    return int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16)


def _rgba(value: str | tuple[int, int, int], alpha: int = 255) -> tuple[int, int, int, int]:
    rgb = _hex_rgb(value) if isinstance(value, str) else value
    return (*rgb, alpha)


def _tint(accent: str, factor: float) -> tuple[int, int, int]:
    br, bg, bb = _hex_rgb(BG_HEX)
    ar, ag, ab = _hex_rgb(accent)
    return (
        int(br + (ar - br) * factor),
        int(bg + (ag - bg) * factor),
        int(bb + (ab - bb) * factor),
    )


def _accent_hex(key: str, color_int: int | None = None) -> str:
    if color_int is not None:
        return f"#{int(color_int) & 0xFFFFFF:06x}"
    return _BANNER_ACCENTS.get(key.lower(), "#8292a8")


_RE_DISCORD_TS = re.compile(r"<t:(\d+)(?::[tTdDfFR])?>")


def _format_static_timestamps(text: str, lang: str = "en") -> str:
    """Replace Discord ``<t:UNIX:STYLE>`` tokens with fixed readable UTC dates for static PNGs."""
    def _repl(match: re.Match[str]) -> str:
        try:
            ts = int(match.group(1))
            dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
            return dt.strftime("%d.%m.%Y %H:%M UTC") if lang == "de" else dt.strftime("%Y-%m-%d %H:%M UTC")
        except (OSError, OverflowError, ValueError):
            return "später" if lang == "de" else "later"

    return _RE_DISCORD_TS.sub(_repl, text)


def _clean_plain(text: str, lang: str = "en") -> str:
    cleaned = _format_static_timestamps(sanitize_text(str(text or "")), lang=lang)
    for tok in ("**", "`", "●", "○", "◌", "⏸", "◆", "✓", "✕", "▲"):
        cleaned = cleaned.replace(tok, "")
    return re.sub(r"\s+", " ", cleaned).strip()


def _parse_title_and_subtitle(title: str, media_type: str, lang: str) -> tuple[str, str, str]:
    """Return ``(category_key, display_title, subtitle)`` neutrally from title & media_type."""
    raw = _clean_plain(title) or "Media item"
    mt = (media_type or "").strip().lower()
    if mt in ("series", "show", "tv", "episode"):
        cat = "tv"
    elif mt in ("movie", "film"):
        cat = "movie"
    else:
        cat = "media"

    # Match original `panorama.py` split for "Title · Staffel N" / "Title · Season N".
    for sep_tok in (" · Staffel ", " · Season "):
        if sep_tok in raw:
            main_part, _, rest = raw.partition(sep_tok)
            lbl = "Staffel" if "Staffel" in sep_tok else "Season"
            return "tv", main_part.strip() or raw, f"{lbl} {rest.strip()}"

    m_se = _RE_SEASON_EP.search(raw)
    if m_se:
        cat = "tv"
        season_n, ep_n = int(m_se.group(1)), int(m_se.group(2))
        main = raw[: m_se.start()].rstrip(" -·|:") or raw
        sub = f"Staffel {season_n}  ·  Folge {ep_n}" if lang == "de" else f"Season {season_n}  ·  Episode {ep_n}"
        return cat, main, sub

    m_s = _RE_SEASON_ONLY.search(raw)
    if m_s:
        cat = "tv"
        season_n = int(m_s.group(1))
        main = raw[: m_s.start()].rstrip(" -·|:") or raw
        sub = f"Staffel {season_n}" if lang == "de" else f"Season {season_n}"
        return cat, main, sub

    return cat, raw, ""


def encode_multipart_payload(
    payload: dict[str, Any],
    *,
    filename: str = BANNER_FILENAME,
    image_bytes: bytes,
    mime: str = BANNER_MIME,
) -> tuple[bytes, str]:
    """Encode Discord ``payload_json`` + ``files[0]`` strictly with Python stdlib."""
    base_name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", base_name).replace("..", "_").lstrip("._")[:64] or BANNER_FILENAME
    safe_mime = mime if mime in ("image/png", "image/jpeg", "image/webp") else BANNER_MIME
    boundary = f"----bpboundary{secrets.token_hex(16)}"
    json_bytes = json.dumps(payload).encode("utf-8")

    parts = [
        f"--{boundary}\r\n".encode("ascii"),
        b'Content-Disposition: form-data; name="payload_json"\r\n',
        b"Content-Type: application/json\r\n\r\n",
        json_bytes,
        b"\r\n",
        f"--{boundary}\r\n".encode("ascii"),
        f'Content-Disposition: form-data; name="files[0]"; filename="{safe_name}"\r\n'.encode("ascii"),
        f"Content-Type: {safe_mime}\r\n\r\n".encode("ascii"),
        image_bytes,
        b"\r\n",
        f"--{boundary}--\r\n".encode("ascii"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def fetch_safe_artwork_bytes(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    resolve_dns: bool = True,
    resolver_fn: Optional[Callable[[str], list[str]]] = None,
    timeout: float = ARTWORK_TIMEOUT_SEC,
    max_bytes: int = MAX_ARTWORK_BYTES,
) -> Optional[bytes]:
    """Fetch opt-in public HTTPS artwork safely (no redirects, size/timeout/IP caps)."""
    from .sync_live_cards import _default_resolver, validate_poster_url

    eff_resolver = resolver_fn or _default_resolver
    safe_url = validate_poster_url(
        url,
        allowed_hosts=allowed_hosts,
        resolve_dns=resolve_dns,
        resolver_fn=eff_resolver,
    )
    if not safe_url:
        return None
    req = urllib.request.Request(safe_url, headers={"User-Agent": "media-sync/1.0"}, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    cap = max(1024, min(int(max_bytes), MAX_ARTWORK_BYTES))
    try:
        with opener.open(req, timeout=max(0.5, min(float(timeout), 10.0))) as resp:
            status = int(resp.status)
            if not (200 <= status < 300):
                return None
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            if not ctype.startswith("image/"):
                return None
            clen = resp.headers.get("Content-Length")
            if clen:
                try:
                    if int(clen) > cap:
                        return None
                except ValueError:
                    return None
            data = resp.read(cap + 1)
            if not data or len(data) > cap:
                return None
            return data
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _open_validated_image(raw_bytes: Optional[bytes]):
    if not raw_bytes or len(raw_bytes) > MAX_ARTWORK_BYTES:
        return None
    from PIL import Image

    try:
        img = Image.open(BytesIO(raw_bytes))
        if img.format not in _ALLOWED_IMAGE_FORMATS:
            img.close()
            return None
        if img.width <= 0 or img.height <= 0 or (img.width * img.height) > MAX_IMAGE_PIXELS:
            img.close()
            return None
        img.load()
        return img
    except Exception:  # noqa: BLE001
        return None


@lru_cache(maxsize=32)
def _find_font_path(bold: bool) -> Optional[str]:
    candidates = (
        ("NotoSans-Bold.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf")
        if bold
        else ("NotoSans-Regular.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf")
    )
    roots = (Path("/usr/share/fonts"), Path("/usr/local/share/fonts"))
    for name in candidates:
        for root in roots:
            if not root.is_dir():
                continue
            direct = root / "noto" / name
            if direct.is_file():
                return str(direct)
            found = next(root.rglob(name), None)
            if found and found.is_file():
                return str(found)
    return None


@lru_cache(maxsize=32)
def _font(size: int, bold: bool = False):
    from PIL import ImageFont

    path = _find_font_path(bold)
    if path:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


@lru_cache(maxsize=8)
def _rounded_mask(size: tuple[int, int], radius: int):
    from PIL import Image, ImageDraw

    w, h = size
    aa = Image.new("L", (w * 2, h * 2), 0)
    ImageDraw.Draw(aa).rounded_rectangle((0, 0, w * 2 - 1, h * 2 - 1), radius * 2, 255)
    return aa.resize((w, h), Image.Resampling.LANCZOS)


@lru_cache(maxsize=1)
def _horiz_fade():
    from PIL import Image

    w, h = MEDIA_BANNER_SIZE
    r, g, b = _hex_rgb(BG_HEX)
    stops = [(0.0, 228), (0.42, 168), (0.78, 68), (1.0, 40)]
    row = Image.new("L", (w, 1), 0)
    px = row.load()
    for x in range(w):
        pos = x / max(1, w - 1)
        alpha = stops[-1][1]
        for i in range(len(stops) - 1):
            p0, a0 = stops[i]
            p1, a1 = stops[i + 1]
            if p0 <= pos <= p1:
                t = (pos - p0) / max(1e-6, p1 - p0)
                t = t * t * (3 - 2 * t)
                alpha = int(a0 + (a1 - a0) * t)
                break
        px[x, 0] = alpha
    overlay = Image.new("RGBA", (w, h), (r, g, b, 255))
    overlay.putalpha(row.resize((w, h), Image.Resampling.BILINEAR))
    return overlay


@lru_cache(maxsize=1)
def _poster_shadow():
    from PIL import Image, ImageDraw, ImageFilter

    pw, ph, blur = POSTER_SIZE[0], POSTER_SIZE[1], 10
    pad = blur * 2 + 8
    shadow = Image.new("RGBA", (pw + pad * 2, ph + pad * 2), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle((pad, pad, pad + pw, pad + ph), 14, (0, 0, 0, 185))
    return shadow.filter(ImageFilter.GaussianBlur(blur)), pad


@lru_cache(maxsize=16)
def _ambient_bg(accent: str, size: tuple[int, int]):
    from PIL import Image, ImageDraw, ImageFilter

    w, h = size
    base = Image.new("RGBA", (w, h), _rgba(BG_HEX, 255))
    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(glow)
    r, g, b = _hex_rgb(accent)
    # Soft overlapping ellipses prevent a dark seam across the center on fallback banners.
    draw.ellipse((-90, -110, int(w * 0.58), int(h * 1.25)), fill=(r, g, b, 56))
    draw.ellipse((int(w * 0.34), -80, int(w * 0.80), int(h * 1.15)), fill=(r, g, b, 26))
    draw.ellipse((int(w * 0.52), -90, w + 110, int(h * 1.25)), fill=(r, g, b, 42))
    glow = glow.filter(ImageFilter.GaussianBlur(72))
    base.alpha_composite(glow)
    return base


def _fit_backdrop(raw_bytes: Optional[bytes]):
    from PIL import Image, ImageEnhance, ImageOps

    src = _open_validated_image(raw_bytes)
    if src is None:
        return None
    try:
        hero = ImageOps.fit(
            src.convert("RGB"),
            MEDIA_BANNER_SIZE,
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.44),
        )
        hero = ImageEnhance.Color(hero).enhance(1.10)
        hero = ImageEnhance.Sharpness(hero).enhance(1.12).convert("RGBA")
        hero.alpha_composite(_horiz_fade())
        return hero
    finally:
        src.close()


def _fit_poster(raw_bytes: Optional[bytes]):
    from PIL import Image, ImageDraw, ImageEnhance, ImageOps

    src = _open_validated_image(raw_bytes)
    if src is None:
        return None
    pw, ph = POSTER_SIZE
    try:
        poster = ImageOps.fit(
            src.convert("RGB"),
            (pw, ph),
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        )
        poster = ImageEnhance.Sharpness(poster).enhance(1.12).convert("RGBA")
        poster.putalpha(_rounded_mask((pw, ph), 14))
        rim = Image.new("RGBA", (pw * 2, ph * 2), (0, 0, 0, 0))
        ImageDraw.Draw(rim).rounded_rectangle(
            (0, 0, pw * 2 - 1, ph * 2 - 1),
            28,
            outline=(255, 255, 255, 55),
            width=2,
        )
        poster.alpha_composite(rim.resize((pw, ph), Image.Resampling.LANCZOS))
        return poster
    finally:
        src.close()


def _text_width(text: str, fnt) -> float:
    return float(fnt.getlength(text))


def _wrap(text: str, fnt, max_w: int, max_lines: int) -> list[str]:
    para = _clean_plain(text)
    if not para:
        return []
    lines: list[str] = []
    while para:
        if _text_width(para, fnt) <= max_w:
            lines.append(para)
            break
        lo, hi = 1, len(para)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _text_width(para[:mid], fnt) <= max_w:
                lo = mid
            else:
                hi = mid - 1
        cut = para.rfind(" ", 0, lo + 1)
        if cut <= 0:
            cut = lo
        lines.append(para[:cut].rstrip())
        para = para[cut:].strip()
    if len(lines) > max_lines:
        kept = lines[:max_lines]
        last = kept[-1]
        while last and _text_width(last + "…", fnt) > max_w:
            last = last[:-1].rstrip()
        kept[-1] = (last + "…") if last else "…"
        return kept
    return lines


def _draw_dot(canvas, cx: int, cy: int, r: int, color: str) -> None:
    from PIL import Image, ImageDraw

    d = r * 8
    dot = Image.new("RGBA", (d, d), (0, 0, 0, 0))
    ImageDraw.Draw(dot).ellipse((2, 2, d - 3, d - 3), fill=_rgba(color, 255))
    canvas.alpha_composite(dot.resize((r * 2, r * 2), Image.Resampling.LANCZOS), (cx - r, cy - r))


def _draw_aa_rect(
    canvas,
    box: tuple[int, int, int, int],
    radius: int,
    fill: tuple[int, int, int, int],
    outline: tuple[int, int, int, int] | None = None,
    width: int = 1,
) -> None:
    from PIL import Image, ImageDraw

    x0, y0, x1, y1 = box
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    layer = Image.new("RGBA", (w * 2, h * 2), (0, 0, 0, 0))
    ImageDraw.Draw(layer).rounded_rectangle(
        (0, 0, w * 2 - 1, h * 2 - 1),
        radius * 2,
        fill=fill,
        outline=outline,
        width=width * 2 if outline else 0,
    )
    canvas.alpha_composite(layer.resize((w, h), Image.Resampling.LANCZOS), (x0, y0))


def _pill_width(text: str, fnt, dot_color: str | None = None, px: int = 14) -> int:
    return int(_text_width(text, fnt)) + px * 2 + (16 if dot_color else 0)


def _draw_pill(
    canvas,
    xy: tuple[int, int],
    text: str,
    fnt,
    bg_rgba: tuple[int, int, int, int],
    fg: str,
    border_rgba: tuple[int, int, int, int] | None = None,
    dot_color: str | None = None,
    px: int = 14,
    py: int = 7,
) -> int:
    from PIL import ImageDraw

    draw = ImageDraw.Draw(canvas)
    bbox = draw.textbbox((0, 0), text, font=fnt)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    dot_space = 16 if dot_color else 0
    pw = tw + px * 2 + dot_space
    ph = max(28, th + py * 2 + 2)
    x, y = xy
    _draw_aa_rect(canvas, (x, y, x + pw, y + ph), ph // 2, bg_rgba, border_rgba, width=1)
    if dot_color:
        _draw_dot(canvas, x + px + 4, y + ph // 2, 4, dot_color)
    draw.text((x + px + dot_space, y + ph // 2), text, fill=fg, font=fnt, anchor="lm")
    return pw


def _quality_pills(quality: str) -> list[str]:
    if not quality:
        return []
    parts = [_clean_plain(p) for p in re.split(r"[/·•]", quality) if _clean_plain(p)]
    filtered = [p for p in parts if p.lower() != "unknown"][:3]
    if not filtered:
        return []
    # Match original single dot-joined quality pill (e.g. "1080p · H.264").
    return [" · ".join(filtered)]


def banner_static_fingerprint(
    *,
    title: str,
    quality: str = "",
    media_type: str = "",
    lang: str = "en",
    poster_bytes: Optional[bytes] = None,
    backdrop_bytes: Optional[bytes] = None,
) -> str:
    """Stable SHA-256 of ONLY static hero banner metadata (matches original ``banner_fingerprint``).

    Dynamic download progress, stage, ETA, speed, and storage stay native Discord
    embed Markdown so pure progress PATCHes reuse ``attachment://hero.png`` via
    ``keep_hero=True`` without re-rendering or re-uploading PNG bytes.
    """
    p_hash = hashlib.sha256(poster_bytes).hexdigest()[:16] if poster_bytes else ""
    b_hash = hashlib.sha256(backdrop_bytes).hexdigest()[:16] if backdrop_bytes else ""
    data = json.dumps(
        [
            MEDIA_BANNER_SIZE,
            BANNER_FILENAME,
            _clean_plain(title),
            _quality_pills(quality),
            media_type.strip().lower(),
            lang if lang in ("en", "de") else "en",
            p_hash,
            b_hash,
        ],
        sort_keys=True,
    )
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def render_media_banner(
    *,
    title: str,
    quality: str = "",
    media_type: str = "",
    lang: str = "en",
    color_int: int | None = None,
    poster_bytes: Optional[bytes] = None,
    backdrop_bytes: Optional[bytes] = None,
) -> Optional[bytes]:
    """Render a static 960x268 rounded cinema-hero PNG banner (strictly static metadata).

    Contains ONLY: darkened backdrop (or ambient glow fallback), left rounded
    poster with drop shadow/hairline rim, neutral category eyebrow, large title
    (+ optional season/episode subtitle), and quality pills. Dynamic progress,
    stage, ETA, speed, and storage remain native Discord embed Markdown.
    Returns ``None`` when the optional Pillow dependency is unavailable.
    """
    if not banners_available():
        return None
    from PIL import ImageDraw

    eff_lang = lang if lang in ("en", "de") else "en"
    # Static neutral cinema cyan accent when no backdrop artwork is provided.
    accent = _accent_hex("downloading", color_int) if color_int is not None else "#38bdf8"
    w, h = MEDIA_BANNER_SIZE

    hero = _fit_backdrop(backdrop_bytes)
    banner = _ambient_bg(accent, MEDIA_BANNER_SIZE).copy() if hero is None else hero
    poster = _fit_poster(poster_bytes)
    draw = ImageDraw.Draw(banner)

    tx = 28
    if poster is not None:
        px, py = 24, 23
        shadow, pad = _poster_shadow()
        banner.alpha_composite(shadow, (px - pad, py - pad + 4))
        banner.alpha_composite(poster, (px, py))
        tx = px + POSTER_SIZE[0] + 26

    cat_key, display_title, season_sub = _parse_title_and_subtitle(title, media_type, eff_lang)
    cat_lbl = _CATEGORY_LABELS[eff_lang][cat_key]

    # Top-left neutral category eyebrow (zero private branding, zero dynamic status pill).
    draw.text((tx, 34), cat_lbl, fill=MUTED_HEX, font=_font(16, True), anchor="lt")

    # Large hero title (+ optional season/episode subtitle).
    max_tw = w - tx - 28
    f36 = _font(36, True)
    if not season_sub and _text_width(display_title, f36) <= max_tw:
        title_fnt = f36
        step_y = 42
    else:
        title_fnt = _font(34, True)
        step_y = 40
    title_lines = _wrap(display_title, title_fnt, max_tw, max_lines=1 if season_sub else 2)
    ty = 64
    for line in title_lines:
        draw.text((tx, ty), line, fill=WHITE_HEX, font=title_fnt, anchor="lt")
        ty += step_y
    if season_sub:
        draw.text((tx, ty + 2), season_sub, fill=SUB_HEX, font=_font(22, False), anchor="lt")

    # Bottom row: static quality pills only (no dynamic progress bar on image).
    pill_y = h - 64
    qx = tx
    pill_fnt = _font(17, True)
    for lbl in _quality_pills(quality):
        pw = _pill_width(lbl, pill_fnt, px=14)
        if qx + pw > w - 24:
            break
        qx += (
            _draw_pill(
                banner,
                (qx, pill_y),
                lbl,
                pill_fnt,
                (15, 23, 36, 215),
                TEXT_HEX,
                border_rgba=(148, 163, 184, 95),
                px=14,
                py=7,
            )
            + 10
        )

    banner.putalpha(_rounded_mask(MEDIA_BANNER_SIZE, 14))
    out = BytesIO()
    banner.save(out, format="PNG", compress_level=3)
    return out.getvalue()


def _gradient_bar(size: tuple[int, int], hex_start: str, hex_end: str, radius: int):
    from PIL import Image

    w, h = max(1, size[0]), max(1, size[1])
    r1, g1, b1 = _hex_rgb(hex_start)
    r2, g2, b2 = _hex_rgb(hex_end)
    grad = Image.new("RGBA", (w, 1), (0, 0, 0, 255))
    px = grad.load()
    for x in range(w):
        t = x / max(1, w - 1)
        px[x, 0] = (int(r1 + (r2 - r1) * t), int(g1 + (g2 - g1) * t), int(b1 + (b2 - b1) * t), 255)
    bar = grad.resize((w, h), Image.Resampling.BILINEAR)
    bar.putalpha(_rounded_mask((w, h), min(radius, w // 2, h // 2)))
    return bar


def render_storage_banner(
    *,
    used_pct: float,
    stage: int = 1,
    stage1_trigger_pct: float = 80.0,
    stage2_trigger_pct: float = 90.0,
    stage3_trigger_pct: float = 95.0,
    label: str = "",
    subtitle: str = "",
    lang: str = "en",
) -> Optional[bytes]:
    """Render a generic 960x200 storage-stage progress PNG banner (zero hardcoded disk size)."""
    if not banners_available():
        return None
    from PIL import ImageDraw

    eff_lang = lang if lang in ("en", "de") else "en"
    eff_stage = max(1, min(3, int(stage)))
    pct = max(0.0, min(100.0, float(used_pct)))
    stage_meta = {
        1: (
            "#38bdf8",
            "#fbbf24",
            ("#38bdf8", "#fbbf24"),
            "STUFE 1 · SANFT" if eff_lang == "de" else "STAGE 1 · SOFT",
            "#fbbf24",
        ),
        2: (
            "#f97316",
            "#f97316",
            ("#f59e0b", "#f97316"),
            "STUFE 2 · ERWEITERT" if eff_lang == "de" else "STAGE 2 · EXTENDED",
            "#fb923c",
        ),
        3: (
            "#ef4444",
            "#ef4444",
            ("#f97316", "#ef4444"),
            "STUFE 3 · KRITISCH" if eff_lang == "de" else "STAGE 3 · CRITICAL",
            "#f87171",
        ),
    }[eff_stage]
    ambient_c, dot_c, bar_grad, pill_lbl, pct_color = stage_meta
    w, h = STORAGE_BANNER_SIZE

    banner = _ambient_bg(ambient_c, STORAGE_BANNER_SIZE).copy()
    draw = ImageDraw.Draw(banner)

    eyebrow = _clean_plain(label)[:48] or ("MEDIENSPEICHER" if eff_lang == "de" else "MEDIA STORAGE")
    draw.text((28, 28), eyebrow.upper(), fill=MUTED_HEX, font=_font(17, True), anchor="lt")

    pct_str = f"{pct:.1f} %".replace(".", ",") if eff_lang == "de" else f"{pct:.1f}%"
    pct_fnt = _font(36, True)
    pct_w = int(_text_width(pct_str, pct_fnt))
    draw.text((w - 28, 20), pct_str, fill=pct_color, font=pct_fnt, anchor="rt")

    pill_fnt = _font(15, True)
    pill_w = _pill_width(pill_lbl, pill_fnt, dot_color=dot_c, px=14)
    pill_x = max(360, w - 28 - pct_w - 16 - pill_w)
    _draw_pill(
        banner,
        (pill_x, 22),
        pill_lbl,
        pill_fnt,
        _rgba(_tint(dot_c, 0.25), 215),
        WHITE_HEX,
        border_rgba=_rgba(dot_c, 215),
        dot_color=dot_c,
        px=14,
        py=7,
    )

    bx, by, bw, bh = 28, 96, w - 56, 24
    _draw_aa_rect(banner, (bx, by, bx + bw, by + bh), 12, (30, 41, 59, 255))
    fill_w = max(14, int(bw * pct / 100.0))
    banner.alpha_composite(_gradient_bar((fill_w, bh), bar_grad[0], bar_grad[1], 12), (bx, by))

    markers = [
        (1, float(stage1_trigger_pct), "#bae6fd", True),
        (2, float(stage2_trigger_pct), "#fed7aa", False),
        (3, float(stage3_trigger_pct), "#fecaca", True),
    ]
    mfnt = _font(14, True)
    for m_stage, m_pct, hi_color, above in markers:
        clamped = max(1.0, min(99.0, m_pct))
        mx = bx + int(bw * clamped / 100.0)
        lbl_txt = f"S{m_stage} {clamped:g} %" if eff_lang == "de" else f"S{m_stage} {clamped:g}%"
        if above:
            draw.line((mx, by - 7, mx, by + bh + 2), fill=WHITE_HEX, width=2)
            draw.text((mx, by - 10), lbl_txt, fill=hi_color if eff_stage == m_stage else MUTED_HEX, font=mfnt, anchor="mb")
        else:
            draw.line((mx, by - 2, mx, by + bh + 7), fill=WHITE_HEX, width=2)
            draw.text((mx, by + bh + 10), lbl_txt, fill=hi_color if eff_stage == m_stage else MUTED_HEX, font=mfnt, anchor="mt")

    if subtitle:
        sub_fnt = _font(17, True)
        s_lines = _wrap(subtitle, sub_fnt, w - 56, max_lines=1)
        if s_lines:
            draw.text((28, h - 20), s_lines[0], fill=TEXT_HEX, font=sub_fnt, anchor="lb")

    banner.putalpha(_rounded_mask(STORAGE_BANNER_SIZE, 14))
    out = BytesIO()
    banner.save(out, format="PNG", compress_level=3)
    return out.getvalue()


def render_status_banner(
    *,
    eyebrow: str,
    title: str,
    subtitle: str = "",
    severity: str = "info",
    lang: str = "en",
    color_int: int | None = None,
) -> Optional[bytes]:
    """Render a 960x172 compact rounded theme/status/panorama PNG banner."""
    if not banners_available():
        return None
    from PIL import ImageDraw

    eff_lang = lang if lang in ("en", "de") else "en"
    sev = _clean_plain(severity or "info").lower()
    accent = _accent_hex(sev, color_int)
    w, h = STATUS_BANNER_SIZE

    banner = _ambient_bg(accent, STATUS_BANNER_SIZE).copy()
    draw = ImageDraw.Draw(banner)

    status_lbl = _STATUS_PILL_LABELS[eff_lang].get(sev, sev.upper()[:16])
    bfnt = _font(15, True)
    bw = _pill_width(status_lbl, bfnt, dot_color=accent, px=14)
    _draw_pill(
        banner,
        (w - 30 - bw, 28),
        status_lbl,
        bfnt,
        _rgba(_tint(accent, 0.25), 220),
        WHITE_HEX,
        border_rgba=_rgba(accent, 215),
        dot_color=accent,
        px=14,
        py=7,
    )

    draw.text((32, 34), _clean_plain(eyebrow).upper()[:36] or "STATUS", fill=MUTED_HEX, font=_font(16, True), anchor="lt")
    max_tw = w - 64 - (bw + 24)
    title_fnt = _font(32, True)
    t_lines = _wrap(title, title_fnt, max(240, max_tw), max_lines=1)
    if t_lines:
        draw.text((32, 68), t_lines[0], fill=WHITE_HEX, font=title_fnt, anchor="lt")

    if subtitle:
        sub_fnt = _font(19, False)
        s_lines = _wrap(_clean_plain(subtitle, lang=eff_lang), sub_fnt, w - 64, max_lines=1)
        if s_lines:
            draw.text((32, h - 30), s_lines[0], fill=TEXT_HEX, font=sub_fnt, anchor="lb")

    banner.putalpha(_rounded_mask(STATUS_BANNER_SIZE, 14))
    out = BytesIO()
    banner.save(out, format="PNG", compress_level=3)
    return out.getvalue()
