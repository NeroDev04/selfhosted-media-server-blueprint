"""Opt-in live-updated neutral Discord progress cards (edit-in-place, rate-limit safe).

Design & safety guarantees:
  - Disabled by default (`MEDIA_SYNC_LIVE_CARDS_ENABLED=false`).
  - Data minimization enabled by default (`minimize_data=True`): strips technical
    release/path suffixes and omits internal IDs or raw file paths from embeds.
  - Zero network calls unless enabled=True, apply_mode=True, and a valid webhook URL is set.
  - Neutral embeds only (no branded banners, no third-party assets, no user mentions).
  - Secret-safe: webhook tokens, exact webhook URLs, API keys, and URL credentials are
    never echoed in logs, payloads, or error strings.
  - Redirect-safe: HTTP 301/302/303/307/308 redirects are refused (no SSRF following).
  - Webhook host allowlist defaults to official Discord hosts unless explicitly opted in.
  - Poster thumbnails require `https://`, exact allowlisted host, AND DNS resolution
    returning public IP addresses only (blocks private/loopback/link-local & rebinding).
  - Handles HTTP 429 `Retry-After` cooldowns, exponential 5xx/network backoff, 404 recovery,
    and per-cycle create burst capping (`max_creates_per_cycle`) after state loss.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import socket
import time
from typing import Any, Callable, Optional
import urllib.error
import urllib.parse
import urllib.request

from .http_client import parse_retry_after, sanitize_text
from .media_titles import extract_canonical_title, normalize_title
from .sync_banners import (
    BANNER_FILENAME,
    BANNER_MIME,
    banner_static_fingerprint,
    banners_available,
    encode_multipart_payload,
    fetch_safe_artwork_bytes,
    render_media_banner,
)
from .sync_cards import (
    DEFAULT_DISCORD_CARD_STYLE,
    extract_quality_label,
    format_size_mb,
    normalize_discord_card_style,
    render_progress_bar,
    truncate_card_title,
)

RATE_LIMIT_MAX_COOLDOWN_SEC = 60.0
ERROR_BACKOFF_BASE_SEC = 5.0

DEFAULT_ALLOWED_WEBHOOK_HOSTS: frozenset[str] = frozenset(
    {
        "discord.com",
        "discordapp.com",
        "canary.discord.com",
        "ptb.discord.com",
    }
)

DEFAULT_ALLOWED_POSTER_HOSTS: frozenset[str] = frozenset(
    {
        "image.tmdb.org",
        "images.tmdb.org",
        "artworks.thetvdb.com",
    }
)

_STAGE_COLORS: dict[str, int] = {
    "downloading": 0x22C5DC,
    "queued": 0x8292A8,
    "pending": 0x8292A8,
    "paused": 0xF89544,
    "importing": 0xA78BFA,
    "indexing": 0xF5C451,
    "completed": 0x25C58C,
    "failed": 0xF05264,
    "unknown": 0x8292A8,
}

_CLASSIC_STAGE_COLORS: dict[str, int] = {
    "downloading": 0x22C5DC,
    "queued": 0x64748B,
    "pending": 0x64748B,
    "paused": 0xF59E0B,
    "importing": 0xF97316,
    "indexing": 0xF97316,
    "completed": 0x22C55E,
    "failed": 0xEF4444,
    "unknown": 0x8B95A5,
}

_STAGE_GLYPHS: dict[str, str] = {
    "downloading": "●",
    "queued": "○",
    "pending": "◌",
    "paused": "⏸",
    "importing": "◆",
    "indexing": "◆",
    "completed": "✓",
    "failed": "✕",
    "unknown": "?",
}

# Keep author eyebrows strictly distinct from stage labels to avoid repetition.
_STAGE_EYEBROWS: dict[str, dict[str, str]] = {
    "en": {
        "downloading": "LIVE",
        "queued": "QUEUE",
        "pending": "PIPELINE",
        "paused": "HOLD",
        "importing": "PIPELINE",
        "indexing": "LIBRARY",
        "completed": "READY",
        "failed": "ACTION NEEDED",
        "unknown": "STATUS CHECK",
    },
    "de": {
        "downloading": "LIVE",
        "queued": "EINGEREIHT",
        "pending": "PIPELINE",
        "paused": "ANGEHALTEN",
        "importing": "PIPELINE",
        "indexing": "BIBLIOTHEK",
        "completed": "BEREIT",
        "failed": "PRÜFUNG NÖTIG",
        "unknown": "STATUS-PRÜFUNG",
    },
}

_ACTION_HINTS: dict[str, dict[str, str]] = {
    "en": {
        "failed": "Check local SABnzbd history or *arr queue (no raw logs or paths shared).",
        "unknown": "Verify local container health and queue API connectivity.",
    },
    "de": {
        "failed": "Lokalen SABnzbd-Verlauf oder *arr-Warteschlange prüfen (keine Rohlogs/Pfade).",
        "unknown": "Lokalen Container-Status und Warteschlangen-API-Erreichbarkeit prüfen.",
    },
}

_PROGRESS_BAR_LEN = 12
_BANNER_PROGRESS_BAR_LEN = 16
_CLASSIC_PROGRESS_BAR_LEN = 16
_PANORAMA_BAR_LEN = 10

_STAGE_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "downloading": "Downloading",
        "queued": "Queued",
        "pending": "Pending",
        "paused": "Paused",
        "importing": "Importing",
        "indexing": "Indexing",
        "completed": "Completed",
        "failed": "Failed",
        "unknown": "Unknown",
    },
    "de": {
        "downloading": "Download läuft",
        "queued": "Warteschlange",
        "pending": "Ausstehend",
        "paused": "Pausiert",
        "importing": "Import läuft",
        "indexing": "Indizierung",
        "completed": "Abgeschlossen",
        "failed": "Fehlgeschlagen",
        "unknown": "Unbekannt",
    },
}

_DETAIL_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "left_queue": "Left active download queue.",
        "sab_failed": "Download failed (check local SABnzbd history).",
        "sab_pending": "Download post-processing pending.",
        "arr_failed": "Import failed or blocked (check local *arr queue).",
        "arr_pending": "Import pending review in *arr queue.",
        "arr_importing": "Moving into media library.",
        "api_unavailable": "Queue API unavailable; status unknown.",
    },
    "de": {
        "left_queue": "Aktive Download-Warteschlange verlassen.",
        "sab_failed": "Download fehlgeschlagen (lokalen SABnzbd-Verlauf prüfen).",
        "sab_pending": "Download-Nachbearbeitung ausstehend.",
        "arr_failed": "Import fehlgeschlagen oder blockiert (lokale *arr-Warteschlange prüfen).",
        "arr_pending": "Import wartet auf Prüfung in der *arr-Warteschlange.",
        "arr_importing": "Wird in die Bibliothek übernommen.",
        "api_unavailable": "Warteschlangen-API nicht erreichbar; Status unbekannt.",
    },
}

_SAB_PENDING_STATUSES: frozenset[str] = frozenset(
    {"queued", "grabbing", "fetching", "extracting", "verifying", "repairing", "moving", "propagating"}
)


def _localize_stage(stage: str, lang: str) -> str:
    clean = sanitize_text(stage or "Downloading")[:48]
    table = _STAGE_LABELS.get(lang, _STAGE_LABELS["en"])
    return table.get(clean.lower(), clean)


def _detail_msg(key: str, lang: str) -> str:
    table = _DETAIL_LABELS.get(lang, _DETAIL_LABELS["en"])
    return table.get(key, _DETAIL_LABELS["en"].get(key, ""))


def classify_terminal_card_state(
    card_key: str,
    entry: dict[str, Any],
    *,
    sab_queue_available: bool = True,
    sab_history: Optional[list[dict[str, Any]]] = None,
    arr_queues: Optional[dict[str, Optional[list[dict[str, Any]]]]] = None,
    lang: str = "en",
) -> tuple[str, float, str]:
    """Classify a tracked card that left the active queue strictly from observed API data.

    Returns ``(canonical_stage, progress_pct, detail_text)`` without exposing raw
    upstream error strings, release names, credentials, or local file paths.
    """
    prev_pct = float(entry.get("last_pct") or 0.0)
    if not sab_queue_available:
        return "Unknown", prev_pct, _detail_msg("api_unavailable", lang)

    nzo_id = card_key[4:].strip().lower() if card_key.startswith("sab:") else ""
    norm_title = normalize_title(str(entry.get("title") or ""))

    # 1. Inspect *arr queues first so post-download import failures override SAB "Completed".
    arr_api_missing = False
    if isinstance(arr_queues, dict):
        for records in arr_queues.values():
            if records is None:
                arr_api_missing = True
                continue
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                dl_id = str(rec.get("downloadId") or "").strip().lower()
                rec_title = normalize_title(str(rec.get("title") or ""))
                matched = bool(nzo_id and dl_id and dl_id == nzo_id) or (
                    not nzo_id and bool(norm_title) and bool(rec_title) and rec_title == norm_title
                )
                if not matched:
                    continue
                t_status = str(rec.get("trackedDownloadStatus") or "").strip().lower()
                t_state = str(rec.get("trackedDownloadState") or "").strip().lower()
                r_status = str(rec.get("status") or "").strip().lower()
                if t_status == "error" or t_state in ("failed", "importblocked") or r_status == "failed":
                    return "Failed", 0.0, _detail_msg("arr_failed", lang)
                if t_state == "importing":
                    return "Importing", 100.0, _detail_msg("arr_importing", lang)
                if t_state == "importpending" or t_status == "warning" or r_status in ("delay", "warning"):
                    return "Pending", 100.0 if t_state == "importpending" else prev_pct, _detail_msg("arr_pending", lang)

    # 2. Inspect SABnzbd history when available.
    if isinstance(sab_history, list):
        for row in sab_history:
            if not isinstance(row, dict):
                continue
            h_id = str(row.get("nzo_id") or "").strip().lower()
            h_name = normalize_title(str(row.get("name") or row.get("filename") or ""))
            matched = bool(nzo_id and h_id and h_id == nzo_id) or (
                not nzo_id and bool(norm_title) and bool(h_name) and h_name == norm_title
            )
            if not matched:
                continue
            h_status = str(row.get("status") or "").strip().lower()
            if h_status == "failed":
                return "Failed", 0.0, _detail_msg("sab_failed", lang)
            if h_status in _SAB_PENDING_STATUSES:
                return "Pending", prev_pct, _detail_msg("sab_pending", lang)

    # 3. If an *arr queue API was unavailable and no failure was proven, report Unknown instead of Completed.
    if arr_api_missing:
        return "Unknown", prev_pct, _detail_msg("api_unavailable", lang)

    return "Completed", 100.0, _detail_msg("left_queue", lang)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP redirects so webhooks cannot be redirected to internal targets."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _is_non_public_ip(host: str) -> bool:
    clean = host.strip("[]")
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return False
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _default_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos if info and info[4]]


def validate_webhook_url(
    url: str,
    *,
    allow_loopback_http: bool = False,
    allow_custom_webhook_host: bool = False,
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_WEBHOOK_HOSTS,
) -> tuple[bool, str]:
    """Validate webhook URL scheme, host allowlist, path shape, and forbid credentials."""
    raw = (url or "").strip()
    if not raw:
        return False, "empty"
    parsed = urllib.parse.urlparse(raw)
    if parsed.username or parsed.password:
        return False, "embedded_credentials_rejected"
    host = (parsed.hostname or "").lower()
    if not host:
        return False, "missing_host"
    if allow_loopback_http and parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return True, "ok"
    if parsed.scheme != "https":
        return False, "https_required"
    if _is_non_public_ip(host) or host == "localhost" or host.endswith(".local") or host.endswith(".invalid"):
        return False, "non_public_host_rejected"
    if not allow_custom_webhook_host:
        if host not in {h.lower() for h in allowed_hosts}:
            return False, "webhook_host_not_allowed"
        if not parsed.path.startswith("/api/webhooks/"):
            return False, "webhook_path_not_allowed"
    return True, "ok"


def validate_poster_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
    resolve_dns: bool = True,
    resolver_fn: Callable[[str], list[str]] = _default_resolver,
) -> str:
    """Allow safe https:// thumbnails on exact allowlisted hosts resolving to public IPs only."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".local") or host.endswith(".invalid"):
        return ""
    if _is_non_public_ip(host):
        return ""
    allowed_l = {h.strip().lower().rstrip(".") for h in allowed_hosts if h.strip()}
    if not allowed_l or host not in allowed_l:
        return ""
    if resolve_dns:
        try:
            addrs = resolver_fn(host)
        except OSError:
            return ""
        if not addrs:
            return ""
        for ip_str in addrs:
            try:
                addr = ipaddress.ip_address(ip_str.strip("[]"))
            except ValueError:
                return ""
            if (
                addr.is_private
                or addr.is_loopback
                or addr.is_link_local
                or addr.is_multicast
                or addr.is_reserved
                or addr.is_unspecified
            ):
                return ""
    return raw


def format_eta(timeleft: Any) -> str:
    """Normalize SABnzbd-style timeleft strings into a concise neutral ETA label."""
    text = str(timeleft or "").strip()
    if not text or text in ("0:00:00", "00:00:00", "-"):
        return ""
    return sanitize_text(text)[:24]


def _format_pct(pct: float, lang: str) -> str:
    return f"{pct:.0f} %" if lang == "de" else f"{pct:.0f}%"


def build_live_embed_payload(
    *,
    title: str,
    stage: str,
    progress_pct: float = 0.0,
    size_mb: float = 0.0,
    mbleft: float | None = None,
    speed_kbs: float = 0.0,
    eta: str = "",
    quality: str = "",
    detail: str = "",
    media_type: str = "",
    poster_url: str = "",
    allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
    resolve_poster_dns: bool = True,
    poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
    source: str = "media-sync",
    lang: str = "en",
    card_style: str = DEFAULT_DISCORD_CARD_STYLE,
    has_banner: bool = False,
) -> dict[str, Any]:
    """Render a neutral, data-minimal, hierarchically structured Discord live card."""
    style = normalize_discord_card_style(card_style)
    use_banner = bool(has_banner) and style == "modern"
    eff_lang = lang if lang in ("en", "de") else "en"
    pct = max(0.0, min(100.0, float(progress_pct)))
    stage_clean = sanitize_text(stage or "Downloading")[:48]
    stage_key = stage_clean.lower()
    stage_display = _localize_stage(stage_clean, eff_lang)
    palette = _STAGE_COLORS if style == "modern" else _CLASSIC_STAGE_COLORS

    if eff_lang == "de":
        lbl_stage, lbl_size, lbl_last, lbl_hint = "Status", "Größe", "zuletzt bekannt", "Hinweis"
        footer_text = f"{sanitize_text(source)[:64]}{'  ·  ' if style == 'modern' else ' · '}Live-Status"
    else:
        lbl_stage, lbl_size, lbl_last, lbl_hint = "Stage", "Size", "last known", "Next Step"
        footer_text = f"{sanitize_text(source)[:64]}{'  ·  ' if style == 'modern' else ' · '}Live Status"

    pct_txt = _format_pct(pct, eff_lang)
    clean_detail = sanitize_text(detail)[:240]
    hint_msg = _ACTION_HINTS.get(eff_lang, _ACTION_HINTS["en"]).get(stage_key, "")
    fields: list[dict[str, Any]] = []

    if use_banner:
        # Exact original Discord embed order (matches `pipeline_render.py` + `panorama.py`):
        # author -> native title -> description (meta + blank line + pct/16-char bare bar) -> inline metrics -> bottom hero image -> footer.
        mt_l = (media_type or "").strip().lower()
        if eff_lang == "de":
            cat_word = "Serie" if mt_l in ("tv", "series", "show", "episode") else ("Film" if mt_l in ("movie", "film") else "Medium")
            lbl_dl, lbl_spd, lbl_eta = "Download", "Tempo", "Restzeit"
        else:
            cat_word = "Series" if mt_l in ("tv", "series", "show", "episode") else ("Movie" if mt_l in ("movie", "film") else "Media")
            lbl_dl, lbl_spd, lbl_eta = "Download", "Speed", "ETA"

        src_label = sanitize_text(source)[:48] or "media-sync"
        meta_parts = [cat_word]
        if quality:
            q_parts = [sanitize_text(p).strip() for p in quality.replace("•", "/").replace("·", "/").split("/") if sanitize_text(p).strip()]
            meta_parts.extend(q_parts[:3])
        sections: list[str] = ["  ·  ".join(meta_parts)]

        bar = render_progress_bar(pct, length=_BANNER_PROGRESS_BAR_LEN, style="slim")
        if stage_key == "failed" and pct <= 0.0:
            sections.append(f"**✗  {clean_detail or stage_display}**")
        elif stage_key == "completed" and clean_detail:
            sections.append(f"**✓  {clean_detail}**")
        elif stage_key == "unknown":
            sections.append(f"**{pct_txt}** ({lbl_last})\n{bar}")
            if clean_detail:
                sections.append(clean_detail)
        else:
            sections.append(f"**{pct_txt}**\n{bar}")
            if clean_detail:
                sections.append(clean_detail)

        if size_mb > 0:
            if mbleft is not None and 0.0 <= float(mbleft) <= size_mb:
                loaded_mb = max(0.0, size_mb - float(mbleft))
                if size_mb >= 1024.0:
                    amt = f"{loaded_mb / 1024.0:.2f} / {size_mb / 1024.0:.2f} GiB"
                else:
                    amt = f"{loaded_mb:.1f} / {size_mb:.1f} MiB"
                if eff_lang == "de":
                    amt = amt.replace(".", ",")
            else:
                amt = format_size_mb(size_mb, lang=eff_lang)
            fields.append({"name": lbl_dl, "value": amt, "inline": True})
        if speed_kbs > 0:
            spd_txt = f"{speed_kbs / 1024.0:.1f} MiB/s"
            if eff_lang == "de":
                spd_txt = spd_txt.replace(".", ",")
            fields.append({"name": lbl_spd, "value": spd_txt, "inline": True})
        if eta:
            fields.append({"name": lbl_eta, "value": sanitize_text(eta)[:24], "inline": True})
        if hint_msg:
            fields.append({"name": lbl_hint, "value": hint_msg, "inline": False})

        embed: dict[str, Any] = {
            "author": {"name": f"{src_label}  ·  {stage_display}"[:256]},
            "title": truncate_card_title(title or "Media item")[:256] or "Media item",
            "description": "\n\n".join(sections)[:3800],
            "color": palette.get(stage_key, palette["unknown"]),
            "image": {"url": f"attachment://{BANNER_FILENAME}"},
            "footer": {"text": footer_text[:100]},
        }
    elif style == "modern":
        glyph = _STAGE_GLYPHS.get(stage_key, "●")
        eyebrows = _STAGE_EYEBROWS.get(eff_lang, _STAGE_EYEBROWS["en"])
        eyebrow = f"{glyph} {eyebrows.get(stage_key, 'LIVE')}"
        bar = render_progress_bar(pct, length=_PROGRESS_BAR_LEN, style="slim")
        if stage_key == "unknown":
            desc_lines = [f"**{stage_display}**  ·  `{bar}`  **{pct_txt}** ({lbl_last})"]
        elif stage_key == "failed" and pct <= 0.0:
            desc_lines = [f"**{stage_display}**"]
        else:
            desc_lines = [f"**{stage_display}**  ·  `{bar}`  **{pct_txt}**"]

        meta_parts: list[str] = []
        if size_mb > 0:
            meta_parts.append(format_size_mb(size_mb, lang=eff_lang))
        if quality:
            meta_parts.append(sanitize_text(quality)[:64])
        if eta:
            meta_parts.append(f"ETA {sanitize_text(eta)[:24]}")
        if meta_parts:
            desc_lines.append("  ·  ".join(meta_parts))
        if clean_detail:
            desc_lines.append(f"> {clean_detail}")
        if hint_msg:
            fields.append({"name": lbl_hint, "value": hint_msg, "inline": False})

        embed: dict[str, Any] = {
            "author": {"name": eyebrow[:256]},
            "title": truncate_card_title(title or "Media item")[:256] or "Media item",
            "description": "\n".join(desc_lines)[:3800],
            "color": palette.get(stage_key, palette["unknown"]),
            "footer": {"text": footer_text[:100]},
        }
    else:
        # Classic plain style: block bar + compact structured fields, zero repetition.
        bar = render_progress_bar(pct, length=_CLASSIC_PROGRESS_BAR_LEN, style="block")
        desc_lines = []
        if stage_key == "unknown":
            desc_lines.append(f"`{bar}`  **{pct_txt}** ({lbl_last})")
        elif not (stage_key == "failed" and pct <= 0.0):
            desc_lines.append(f"`{bar}`  **{pct_txt}**")
        if size_mb > 0:
            desc_lines.append(f"{lbl_size}: **{format_size_mb(size_mb, lang=eff_lang)}**")
        if clean_detail:
            desc_lines.append(clean_detail)

        fields.append({"name": lbl_stage, "value": stage_display, "inline": True})
        if eta:
            fields.append({"name": "ETA", "value": sanitize_text(eta)[:24], "inline": True})
        if quality:
            fields.append({"name": "Format", "value": sanitize_text(quality)[:64], "inline": True})
        if hint_msg:
            fields.append({"name": lbl_hint, "value": hint_msg, "inline": False})

        embed = {
            "title": truncate_card_title(title or "Media item")[:256] or "Media item",
            "color": palette.get(stage_key, palette["unknown"]),
            "footer": {"text": footer_text[:100]},
        }
        if desc_lines:
            embed["description"] = "\n".join(desc_lines)[:3800]

    if fields:
        embed["fields"] = fields
    safe_poster = "" if use_banner else validate_poster_url(
        poster_url,
        allowed_hosts=allowed_poster_hosts,
        resolve_dns=resolve_poster_dns,
        resolver_fn=poster_resolver_fn,
    )
    if safe_poster:
        embed["thumbnail"] = {"url": safe_poster}

    return {
        "embeds": [embed],
        "allowed_mentions": {"parse": []},
    }


def build_panorama_embed_payload(
    items: list[dict[str, Any]],
    *,
    title: str = "",
    source: str = "media-sync",
    lang: str = "en",
    card_style: str = DEFAULT_DISCORD_CARD_STYLE,
    has_banner: bool = False,
    max_items: int = 8,
    poster_url: str = "",
    allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
    resolve_poster_dns: bool = True,
    poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
) -> dict[str, Any]:
    """Render a compact multi-item Discord Panorama summary embed (read-only, data-minimal)."""
    style = normalize_discord_card_style(card_style)
    use_banner = bool(has_banner) and style == "modern"
    palette = _STAGE_COLORS if style == "modern" else _CLASSIC_STAGE_COLORS
    bar_style = "slim" if style == "modern" else "block"
    sep = "  ·  " if style == "modern" else " · "
    eff_lang = lang if lang in ("en", "de") else "en"
    counts: dict[str, int] = {
        "downloading": 0,
        "importing": 0,
        "pending": 0,
        "paused": 0,
        "completed": 0,
        "failed": 0,
        "unknown": 0,
    }
    clean_items = [it for it in items if isinstance(it, dict)]
    for it in clean_items:
        sk = sanitize_text(it.get("stage") or "downloading").lower()
        if sk == "indexing":
            sk = "importing"
        elif sk == "queued":
            sk = "pending"
        if sk in counts:
            counts[sk] += 1
        else:
            counts["downloading"] += 1

    # Highest-severity accent color for instant scanability.
    if counts["failed"] > 0:
        color = palette["failed"]
        hdr_glyph = "✕"
    elif counts["unknown"] > 0:
        color = palette["unknown"]
        hdr_glyph = "?"
    elif counts["importing"] > 0 or counts["paused"] > 0:
        color = palette["importing"]
        hdr_glyph = "◆"
    elif counts["downloading"] > 0:
        color = palette["downloading"]
        hdr_glyph = "●"
    elif counts["completed"] > 0:
        color = palette["completed"]
        hdr_glyph = "✓"
    else:
        color = palette["pending"]
        hdr_glyph = "○"

    eyebrow = f"{hdr_glyph} PANORAMA" if style == "modern" else "PANORAMA"
    if eff_lang == "de":
        eff_title = truncate_card_title(title or "Aktive Medien-Warteschlange")
        empty_txt = "Derzeit keine aktiven oder offenen Einträge."
        more_tpl = "… und {n} weitere Einträge"
        footer_text = f"{sanitize_text(source)[:64]}{sep}Panorama"
        lbl_map = [
            ("downloading", "Aktiv"),
            ("importing", "Import"),
            ("pending", "Ausstehend"),
            ("paused", "Pausiert"),
            ("completed", "Fertig"),
            ("failed", "Fehler"),
            ("unknown", "Unbekannt"),
        ]
    else:
        eff_title = truncate_card_title(title or "Active Media Queue")
        empty_txt = "No active or tracked items right now."
        more_tpl = "… and {n} more items"
        footer_text = f"{sanitize_text(source)[:64]}{sep}Panorama"
        lbl_map = [
            ("downloading", "Active"),
            ("importing", "Importing"),
            ("pending", "Pending"),
            ("paused", "Paused"),
            ("completed", "Done"),
            ("failed", "Failed"),
            ("unknown", "Unknown"),
        ]

    # Single dot-separated summary strip stays balanced for any count (avoids 3+2 field grids).
    summary_parts = [f"**{counts[k]}** {lbl}" for k, lbl in lbl_map if counts[k] > 0]
    summary_line = sep.join(summary_parts)

    lines: list[str] = []
    cap = max(1, int(max_items))
    for it in clean_items[:cap]:
        st_raw = sanitize_text(it.get("stage") or "Downloading")
        sk = st_raw.lower()
        glyph = _STAGE_GLYPHS.get(sk, "●")
        st_disp = _localize_stage(st_raw, eff_lang)
        pct = max(0.0, min(100.0, float(it.get("progress_pct") or 0.0)))
        bar = render_progress_bar(pct, length=_PANORAMA_BAR_LEN, style=bar_style)
        name = truncate_card_title(str(it.get("title") or "Media item"), max_len=48)
        size_mb = float(it.get("size_mb") or 0.0)
        suffix = f"{sep}{format_size_mb(size_mb, lang=eff_lang)}" if size_mb > 0 else ""
        head = f"{glyph} **{name}**" if style == "modern" else f"**{name}**"
        lines.append(f"{head}\n`{bar}`  {_format_pct(pct, eff_lang)}{sep}{st_disp}{suffix}")

    if not lines:
        description = empty_txt
    else:
        if len(clean_items) > cap:
            lines.append(more_tpl.format(n=len(clean_items) - cap))
        blocks = [summary_line, *lines] if summary_line else lines
        description = "\n\n".join(blocks)

    embed: dict[str, Any] = {
        "description": description[:3800],
        "color": color,
        "footer": {"text": footer_text[:100]},
    }
    if use_banner:
        embed["image"] = {"url": f"attachment://{BANNER_FILENAME}"}
    else:
        embed["author"] = {"name": eyebrow[:256]}
        embed["title"] = eff_title[:256]

    safe_poster = "" if use_banner else validate_poster_url(
        poster_url,
        allowed_hosts=allowed_poster_hosts,
        resolve_dns=resolve_poster_dns,
        resolver_fn=poster_resolver_fn,
    )
    if safe_poster:
        embed["thumbnail"] = {"url": safe_poster}

    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def _payload_fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class DiscordLiveTransport:
    """Rate-limit-safe, redirect-free Discord webhook client supporting create, edit, delete."""

    def __init__(
        self,
        webhook_url: str = "",
        *,
        timeout: float = 10.0,
        source: str = "media-sync",
        allow_loopback_http: bool = False,
        allow_custom_webhook_host: bool = False,
        allowed_webhook_hosts: frozenset[str] = DEFAULT_ALLOWED_WEBHOOK_HOSTS,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.webhook_url = (webhook_url or "").strip().rstrip("/")
        self.timeout = timeout
        self.source = source
        self.allow_loopback_http = allow_loopback_http
        self.allow_custom_webhook_host = allow_custom_webhook_host
        self.allowed_webhook_hosts = allowed_webhook_hosts
        self._time = time_fn
        self._cooldown_until = 0.0
        self._consecutive_errors = 0
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())

    def is_valid(self) -> tuple[bool, str]:
        return validate_webhook_url(
            self.webhook_url,
            allow_loopback_http=self.allow_loopback_http,
            allow_custom_webhook_host=self.allow_custom_webhook_host,
            allowed_hosts=self.allowed_webhook_hosts,
        )

    def _safe_err(self, text: str) -> str:
        clean = sanitize_text(text)
        if self.webhook_url:
            clean = clean.replace(self.webhook_url, "***")
        return clean

    def _in_cooldown(self) -> bool:
        return self._time() < self._cooldown_until

    def _apply_error_backoff(self) -> None:
        self._consecutive_errors += 1
        delay = min(RATE_LIMIT_MAX_COOLDOWN_SEC, ERROR_BACKOFF_BASE_SEC * (2 ** min(4, self._consecutive_errors - 1)))
        self._cooldown_until = max(self._cooldown_until, self._time() + delay)

    def _url_with_query(self, suffix: str = "", query: str = "") -> str:
        parsed = urllib.parse.urlparse(self.webhook_url)
        base_path = parsed.path.rstrip("/") + suffix
        new_query = query if query else parsed.query
        return urllib.parse.urlunparse(parsed._replace(path=base_path, query=new_query))

    def _request_raw(
        self,
        method: str,
        url: str,
        *,
        body: Optional[bytes] = None,
        content_type: str = "application/json",
    ) -> tuple[Optional[int], Any, str]:
        if self._in_cooldown():
            return 429, None, "rate_limited"
        headers = {"User-Agent": f"{self.source}/1.0"}
        if body is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status = int(resp.status)
                self._consecutive_errors = 0
                raw = resp.read().decode("utf-8", errors="replace")
                if not raw.strip():
                    return status, None, "ok"
                try:
                    return status, json.loads(raw), "ok"
                except json.JSONDecodeError:
                    return status, None, "invalid_json"
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            if 300 <= status < 400:
                self._apply_error_backoff()
                return status, None, "redirect_rejected"
            if status == 429:
                raw_ra = exc.headers.get("Retry-After") if exc.headers else None
                body_ra = None
                try:
                    raw_body = exc.read(4096).decode("utf-8", errors="ignore")
                    parsed_body = json.loads(raw_body) if raw_body.strip() else None
                    if isinstance(parsed_body, dict):
                        body_ra = parsed_body.get("retry_after")
                except Exception:
                    body_ra = None
                retry_after = parse_retry_after(
                    raw_ra,
                    default=5.0,
                    min_sec=1.0,
                    max_sec=RATE_LIMIT_MAX_COOLDOWN_SEC,
                    body_retry_after=body_ra,
                )
                self._cooldown_until = self._time() + retry_after
                return 429, None, "http_429"
            if status >= 500:
                self._apply_error_backoff()
            return status, None, f"http_{status}"
        except Exception as exc:
            self._apply_error_backoff()
            return None, None, self._safe_err(type(exc).__name__)

    def _request(self, method: str, url: str, payload: Optional[dict[str, Any]] = None) -> tuple[Optional[int], Any, str]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        return self._request_raw(method, url, body=data, content_type="application/json")

    def _send_with_optional_banner(
        self,
        method: str,
        url: str,
        payload: dict[str, Any],
        *,
        image_bytes: Optional[bytes] = None,
        image_alt: str = "",
        keep_hero: bool = False,
        clear_attachments: bool = False,
    ) -> tuple[Optional[int], Any, str]:
        embeds = payload.get("embeds")
        if keep_hero and method == "PATCH" and isinstance(embeds, list) and embeds:
            kept = {
                **payload,
                "embeds": [{**{k: v for k, v in embeds[0].items() if k != "thumbnail"}, "image": {"url": f"attachment://{BANNER_FILENAME}"}}],
            }
            return self._request(method, url, kept)
        if image_bytes and isinstance(embeds, list) and embeds:
            mp_payload = {
                **payload,
                "embeds": [{**{k: v for k, v in embeds[0].items() if k != "thumbnail"}, "image": {"url": f"attachment://{BANNER_FILENAME}"}}],
                "attachments": [{"id": 0, "filename": BANNER_FILENAME, "description": sanitize_text(image_alt)[:1024]}],
            }
            body, ctype = encode_multipart_payload(
                mp_payload,
                filename=BANNER_FILENAME,
                image_bytes=image_bytes,
                mime=BANNER_MIME,
            )
            status, resp_body, err = self._request_raw(method, url, body=body, content_type=ctype)
            if status not in (400, 413):
                return status, resp_body, err
            # Graceful single fallback to clean embed JSON if attachment is rejected.
            fallback_emb = {k: v for k, v in embeds[0].items() if k != "image"}
            fb_payload: dict[str, Any] = {**payload, "embeds": [fallback_emb]}
            if method == "PATCH":
                fb_payload["attachments"] = []
            return self._request(method, url, fb_payload)
        if clear_attachments and method == "PATCH":
            payload = {**payload, "attachments": []}
        return self._request(method, url, payload)

    def create_message(
        self,
        payload: dict[str, Any],
        *,
        image_bytes: Optional[bytes] = None,
        image_alt: str = "",
    ) -> tuple[Optional[str], str]:
        valid, reason = self.is_valid()
        if not valid:
            return None, f"invalid_webhook:{reason}"
        url = self._url_with_query(query="wait=true")
        status, body, err = self._send_with_optional_banner(
            "POST",
            url,
            payload,
            image_bytes=image_bytes,
            image_alt=image_alt,
        )
        if status is not None and 200 <= status < 300 and isinstance(body, dict) and body.get("id"):
            return str(body["id"]), "created"
        if status is not None and 200 <= status < 300:
            return None, "created_no_id"
        return None, err

    def edit_message(
        self,
        message_id: str,
        payload: dict[str, Any],
        *,
        image_bytes: Optional[bytes] = None,
        image_alt: str = "",
        keep_hero: bool = False,
        clear_attachments: bool = False,
    ) -> tuple[bool, str]:
        valid, reason = self.is_valid()
        if not valid:
            return False, f"invalid_webhook:{reason}"
        safe_id = urllib.parse.quote(str(message_id), safe="")
        url = self._url_with_query(suffix=f"/messages/{safe_id}")
        status, _, err = self._send_with_optional_banner(
            "PATCH",
            url,
            payload,
            image_bytes=image_bytes,
            image_alt=image_alt,
            keep_hero=keep_hero,
            clear_attachments=clear_attachments,
        )
        if status is not None and 200 <= status < 300:
            return True, "edited"
        return False, err

    def delete_message(self, message_id: str) -> tuple[bool, str]:
        valid, reason = self.is_valid()
        if not valid:
            return False, f"invalid_webhook:{reason}"
        safe_id = urllib.parse.quote(str(message_id), safe="")
        url = self._url_with_query(suffix=f"/messages/{safe_id}")
        status, _, err = self._request("DELETE", url)
        if status is not None and (200 <= status < 300 or status == 404):
            return True, "deleted"
        return False, err


def slots_to_card_items(
    sab_queue: Optional[dict[str, Any]],
    *,
    max_active: int = 5,
    minimize_data: bool = True,
) -> list[dict[str, Any]]:
    """Convert SABnzbd queue slots into neutral, optionally minimized live-card dicts."""
    if not isinstance(sab_queue, dict):
        return []
    slots = sab_queue.get("slots") or []
    out: list[dict[str, Any]] = []
    for slot in slots[: max(1, int(max_active))]:
        if not isinstance(slot, dict):
            continue
        raw_name = sanitize_text(slot.get("filename") or "Download")
        display_name = sanitize_text(extract_canonical_title(raw_name) or raw_name) if minimize_data else raw_name
        nzo_id = str(slot.get("nzo_id") or "").strip()
        key = f"sab:{nzo_id}" if nzo_id else f"title:{normalize_title(raw_name)}"
        try:
            pct = float(slot.get("percentage") or 0.0)
        except (TypeError, ValueError):
            pct = 0.0
        try:
            size_mb = float(slot.get("mb") or 0.0)
        except (TypeError, ValueError):
            size_mb = 0.0
        mbleft_val: Optional[float] = None
        if slot.get("mbleft") is not None:
            try:
                mbleft_val = max(0.0, float(slot["mbleft"]))
            except (TypeError, ValueError):
                mbleft_val = None
        try:
            speed_kbs = max(0.0, float(slot.get("kbpersec") or sab_queue.get("kbpersec") or 0.0))
        except (TypeError, ValueError):
            speed_kbs = 0.0
        raw_status = str(slot.get("status") or "Downloading").strip()
        out.append(
            {
                "key": key,
                "title": display_name,
                "stage": raw_status,
                "progress_pct": pct,
                "size_mb": size_mb,
                "mbleft": mbleft_val,
                "speed_kbs": speed_kbs,
                "eta": format_eta(slot.get("timeleft")),
                "quality": extract_quality_label(raw_name),
                "media_type": sanitize_text(slot.get("media_type") or "")[:16],
                "poster_url": "" if minimize_data else str(slot.get("poster_url") or ""),
                "backdrop_url": "" if minimize_data else str(slot.get("backdrop_url") or ""),
            }
        )
    return out


def static_banner_alt(
    title: str,
    quality: str = "",
    *,
    media_type: str = "",
    lang: str = "en",
) -> str:
    """Return a strictly static, truthful alt-text describing only ``hero.png`` contents.

    Because progress/stage/terminal PATCHes reuse ``attachment://hero.png`` via
    ``keep_hero=True`` without re-uploading bytes, dynamic status or percentage
    must never be encoded in attachment alt-text.
    """
    mt_l = (media_type or "").strip().lower()
    if lang == "de":
        prefix = "Serienbanner" if mt_l in ("tv", "series", "show", "episode") else (
            "Filmbanner" if mt_l in ("movie", "film") else "Medienbanner"
        )
    else:
        prefix = "Series banner" if mt_l in ("tv", "series", "show", "episode") else (
            "Movie banner" if mt_l in ("movie", "film") else "Media banner"
        )
    clean_title = sanitize_text(title)[:80] or ("Medium" if lang == "de" else "Media item")
    parts = [f"{prefix}: {clean_title}"]
    clean_q = sanitize_text(quality)[:48]
    if clean_q and clean_q.lower() != "unknown":
        parts.append(clean_q)
    return " — ".join(parts)[:1024]


class LiveCardManager:
    """Tracks active download cards and updates Discord messages in place."""

    def __init__(
        self,
        transport: DiscordLiveTransport,
        *,
        min_edit_sec: float = 30.0,
        max_active: int = 5,
        max_creates_per_cycle: int = 2,
        delete_on_complete: bool = False,
        allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
        resolve_poster_dns: bool = True,
        poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
        source: str = "media-sync",
        lang: str = "en",
        card_style: str = DEFAULT_DISCORD_CARD_STYLE,
        minimize_data: bool = True,
        banners_enabled: Optional[bool] = None,
    ) -> None:
        self.transport = transport
        self.min_edit_sec = max(1.0, float(min_edit_sec))
        self.max_active = max(1, int(max_active))
        self.max_creates_per_cycle = max(1, int(max_creates_per_cycle))
        self.delete_on_complete = bool(delete_on_complete)
        self.allowed_poster_hosts = allowed_poster_hosts
        self.resolve_poster_dns = resolve_poster_dns
        self.poster_resolver_fn = poster_resolver_fn
        self.source = source
        self.lang = lang if lang in ("en", "de") else "en"
        self.card_style = normalize_discord_card_style(card_style)
        self.minimize_data = bool(minimize_data)
        want_banners = banners_available() if banners_enabled is None else bool(banners_enabled and banners_available())
        self.banners_enabled = (self.card_style == "modern") and want_banners
        self._cards: dict[str, dict[str, Any]] = {}

    def _resolve_artwork_bytes(self, item: dict[str, Any]) -> tuple[Optional[bytes], Optional[bytes]]:
        poster_b = item.get("poster_bytes") if isinstance(item.get("poster_bytes"), (bytes, bytearray)) else None
        backdrop_b = item.get("backdrop_bytes") if isinstance(item.get("backdrop_bytes"), (bytes, bytearray)) else None
        p_out = bytes(poster_b) if poster_b else None
        b_out = bytes(backdrop_b) if backdrop_b else None
        if not self.minimize_data:
            if p_out is None and item.get("poster_url"):
                p_out = fetch_safe_artwork_bytes(
                    str(item.get("poster_url") or ""),
                    allowed_hosts=self.allowed_poster_hosts,
                    resolve_dns=self.resolve_poster_dns,
                    resolver_fn=self.poster_resolver_fn,
                )
            if b_out is None and item.get("backdrop_url"):
                b_out = fetch_safe_artwork_bytes(
                    str(item.get("backdrop_url") or ""),
                    allowed_hosts=self.allowed_poster_hosts,
                    resolve_dns=self.resolve_poster_dns,
                    resolver_fn=self.poster_resolver_fn,
                )
        return p_out, b_out

    def _banner_alt(self, title: str, quality: str, media_type: str = "") -> str:
        return static_banner_alt(title, quality, media_type=media_type, lang=self.lang)

    def load(self, data: Any) -> None:
        if isinstance(data, dict):
            self._cards = {
                str(k): dict(v)
                for k, v in data.items()
                if isinstance(v, dict)
            }

    def export(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self._cards.items()}

    def sync(
        self,
        active_items: list[dict[str, Any]],
        *,
        now: float,
        apply_actions: bool,
        sab_queue_available: bool = True,
        sab_history: Optional[list[dict[str, Any]]] = None,
        arr_queues: Optional[dict[str, Optional[list[dict[str, Any]]]]] = None,
    ) -> dict[str, Any]:
        """Reconcile active items against tracked live cards (zero HTTP unless apply_actions=True)."""
        summary: dict[str, Any] = {
            "enabled": True,
            "ok": True,
            "dry_run": not apply_actions,
            "active_count": len(active_items[: self.max_active]),
            "tracked_count": len(self._cards),
            "actions": [],
            "errors": [],
            "blocked": False,
        }
        if apply_actions:
            valid, reason = self.transport.is_valid()
            if not valid:
                summary.update({"ok": False, "blocked": True, "reason": f"invalid_webhook:{reason}"})
                return summary

        creates_this_cycle = 0
        active_keys: set[str] = set()
        for item in active_items[: self.max_active]:
            if not isinstance(item, dict) or not item.get("key"):
                continue
            key = str(item["key"])
            active_keys.add(key)
            stage = sanitize_text(item.get("stage") or "Downloading")
            item_pct = float(item.get("progress_pct") or 0.0)
            item_title = str(item.get("title") or "Download")
            item_quality = str(item.get("quality") or "")
            item_mtype = str(item.get("media_type") or "")
            poster_b: Optional[bytes] = None
            backdrop_b: Optional[bytes] = None
            b_fp = ""
            use_banner = self.banners_enabled
            if use_banner:
                poster_b, backdrop_b = self._resolve_artwork_bytes(item) if apply_actions else (
                    bytes(item["poster_bytes"]) if isinstance(item.get("poster_bytes"), (bytes, bytearray)) else None,
                    bytes(item["backdrop_bytes"]) if isinstance(item.get("backdrop_bytes"), (bytes, bytearray)) else None,
                )
                b_fp = banner_static_fingerprint(
                    title=item_title,
                    quality=item_quality,
                    media_type=item_mtype,
                    lang=self.lang,
                    poster_bytes=poster_b,
                    backdrop_bytes=backdrop_b,
                )
            payload = build_live_embed_payload(
                title=item_title,
                stage=stage,
                progress_pct=item_pct,
                size_mb=float(item.get("size_mb") or 0.0),
                mbleft=item.get("mbleft"),
                speed_kbs=float(item.get("speed_kbs") or 0.0),
                eta=str(item.get("eta") or ""),
                quality=item_quality,
                detail=str(item.get("detail") or ""),
                media_type=item_mtype,
                poster_url=str(item.get("poster_url") or ""),
                allowed_poster_hosts=self.allowed_poster_hosts,
                resolve_poster_dns=self.resolve_poster_dns,
                poster_resolver_fn=self.poster_resolver_fn,
                source=self.source,
                lang=self.lang,
                card_style=self.card_style,
                has_banner=use_banner,
            )
            fp = _payload_fingerprint({**payload, "_bfp": b_fp}) if use_banner else _payload_fingerprint(payload)
            entry = self._cards.get(key)

            if entry is None or not entry.get("message_id"):
                if creates_this_cycle >= self.max_creates_per_cycle:
                    summary["actions"].append({"key": key, "op": "deferred_burst_cap", "stage": stage})
                    continue
                creates_this_cycle += 1
                summary["actions"].append({"key": key, "op": "create", "stage": stage})
                if apply_actions:
                    hero_png = (
                        render_media_banner(
                            title=item_title,
                            quality=item_quality,
                            media_type=item_mtype,
                            lang=self.lang,
                            poster_bytes=poster_b,
                            backdrop_bytes=backdrop_b,
                        )
                        if use_banner
                        else None
                    )
                    if use_banner and hero_png is None:
                        payload = build_live_embed_payload(
                            title=item_title,
                            stage=stage,
                            progress_pct=item_pct,
                            size_mb=float(item.get("size_mb") or 0.0),
                            eta=str(item.get("eta") or ""),
                            quality=item_quality,
                            detail=str(item.get("detail") or ""),
                            poster_url=str(item.get("poster_url") or ""),
                            allowed_poster_hosts=self.allowed_poster_hosts,
                            resolve_poster_dns=self.resolve_poster_dns,
                            poster_resolver_fn=self.poster_resolver_fn,
                            source=self.source,
                            lang=self.lang,
                            card_style=self.card_style,
                            has_banner=False,
                        )
                    msg_id, status = self.transport.create_message(
                        payload,
                        image_bytes=hero_png,
                        image_alt=self._banner_alt(item_title, item_quality, item_mtype) if hero_png else "",
                    )
                    if msg_id:
                        self._cards[key] = {
                            "message_id": msg_id,
                            "fingerprint": fp,
                            "banner_fp": b_fp if hero_png else "",
                            "has_banner": bool(hero_png),
                            "stage": stage.lower(),
                            "last_pct": item_pct,
                            "updated_at": now,
                            "title": sanitize_text(item_title)[:120],
                            "quality": sanitize_text(item_quality)[:64],
                            "media_type": sanitize_text(item_mtype)[:16],
                        }
                    else:
                        summary["errors"].append(f"create:{key}:{status}")
                        summary["ok"] = False
                continue

            if entry.get("fingerprint") == fp:
                summary["actions"].append({"key": key, "op": "noop", "stage": stage})
                continue

            stage_changed = str(entry.get("stage") or "").lower() != stage.lower()
            elapsed = now - float(entry.get("updated_at") or 0.0)
            if not stage_changed and elapsed < self.min_edit_sec:
                summary["actions"].append({"key": key, "op": "throttled", "stage": stage})
                continue

            summary["actions"].append({"key": key, "op": "edit", "stage": stage})
            if apply_actions:
                keep_hero = bool(use_banner and entry.get("has_banner") and entry.get("banner_fp") == b_fp)
                hero_png = None
                if use_banner and not keep_hero:
                    hero_png = render_media_banner(
                        title=item_title,
                        quality=item_quality,
                        media_type=item_mtype,
                        lang=self.lang,
                        poster_bytes=poster_b,
                        backdrop_bytes=backdrop_b,
                    )
                if use_banner and not keep_hero and hero_png is None:
                    payload = build_live_embed_payload(
                        title=item_title,
                        stage=stage,
                        progress_pct=item_pct,
                        size_mb=float(item.get("size_mb") or 0.0),
                        eta=str(item.get("eta") or ""),
                        quality=item_quality,
                        detail=str(item.get("detail") or ""),
                        poster_url=str(item.get("poster_url") or ""),
                        allowed_poster_hosts=self.allowed_poster_hosts,
                        resolve_poster_dns=self.resolve_poster_dns,
                        poster_resolver_fn=self.poster_resolver_fn,
                        source=self.source,
                        lang=self.lang,
                        card_style=self.card_style,
                        has_banner=False,
                    )
                ok, status = self.transport.edit_message(
                    str(entry["message_id"]),
                    payload,
                    image_bytes=hero_png,
                    image_alt=self._banner_alt(item_title, item_quality, item_mtype) if hero_png else "",
                    keep_hero=keep_hero,
                    clear_attachments=(not use_banner and bool(entry.get("has_banner"))),
                )
                if ok:
                    entry.update(
                        {
                            "fingerprint": fp,
                            "banner_fp": b_fp if (hero_png or keep_hero) else "",
                            "has_banner": bool(hero_png or keep_hero),
                            "stage": stage.lower(),
                            "last_pct": item_pct,
                            "updated_at": now,
                            "quality": sanitize_text(item_quality)[:64],
                            "media_type": sanitize_text(item_mtype)[:16],
                        }
                    )
                elif status == "http_404":
                    entry.pop("message_id", None)
                    summary["errors"].append(f"edit:{key}:http_404_cleared")
                    summary["ok"] = False
                else:
                    summary["errors"].append(f"edit:{key}:{status}")
                    summary["ok"] = False

        # Finalize cards that left the active queue
        for key in list(self._cards):
            if key in active_keys:
                continue
            entry = self._cards[key]
            msg_id = str(entry.get("message_id") or "")
            term_stage, term_pct, term_detail = classify_terminal_card_state(
                key,
                entry,
                sab_queue_available=sab_queue_available,
                sab_history=sab_history,
                arr_queues=arr_queues,
                lang=self.lang,
            )
            term_key = term_stage.lower()

            # Only auto-delete when completion is truly confirmed (never hide failures/outages!)
            if self.delete_on_complete and term_key == "completed":
                summary["actions"].append({"key": key, "op": "delete"})
                if apply_actions and msg_id:
                    ok, status = self.transport.delete_message(msg_id)
                    if ok:
                        self._cards.pop(key, None)
                    else:
                        summary["errors"].append(f"delete:{key}:{status}")
                        summary["ok"] = False
                elif apply_actions:
                    self._cards.pop(key, None)
                continue

            if str(entry.get("stage") or "").lower() == term_key:
                continue
            term_title = str(entry.get("title") or key)
            term_quality = str(entry.get("quality") or "")
            term_mtype = str(entry.get("media_type") or "")
            term_bfp = (
                banner_static_fingerprint(
                    title=term_title,
                    quality=term_quality,
                    media_type=term_mtype,
                    lang=self.lang,
                )
                if self.banners_enabled
                else ""
            )
            term_keep_hero = bool(
                apply_actions
                and self.banners_enabled
                and entry.get("has_banner")
                and bool(entry.get("banner_fp"))
            )
            term_hero = (
                render_media_banner(
                    title=term_title,
                    quality=term_quality,
                    media_type=term_mtype,
                    lang=self.lang,
                )
                if (apply_actions and self.banners_enabled and not term_keep_hero)
                else None
            )
            term_has_banner = bool(term_hero or term_keep_hero)
            final_payload = build_live_embed_payload(
                title=term_title,
                stage=term_stage,
                progress_pct=term_pct,
                quality=term_quality,
                detail=term_detail,
                media_type=term_mtype,
                source=self.source,
                lang=self.lang,
                card_style=self.card_style,
                has_banner=term_has_banner,
            )
            op_name = "complete" if term_key == "completed" else term_key
            summary["actions"].append({"key": key, "op": op_name, "stage": term_stage})
            if apply_actions and msg_id:
                ok, status = self.transport.edit_message(
                    msg_id,
                    final_payload,
                    image_bytes=term_hero,
                    image_alt=self._banner_alt(term_title, term_quality, term_mtype) if term_hero else "",
                    keep_hero=term_keep_hero,
                    clear_attachments=(not term_has_banner and bool(entry.get("has_banner"))),
                )
                if ok:
                    saved_bfp = str(entry.get("banner_fp") or "") if term_keep_hero else (term_bfp if term_hero else "")
                    entry.update(
                        {
                            "fingerprint": _payload_fingerprint({**final_payload, "_bfp": saved_bfp}) if term_has_banner else _payload_fingerprint(final_payload),
                            "banner_fp": saved_bfp,
                            "has_banner": term_has_banner,
                            "stage": term_key,
                            "last_pct": term_pct,
                            "updated_at": now,
                        }
                    )
                elif status == "http_404":
                    self._cards.pop(key, None)
                else:
                    summary["errors"].append(f"{op_name}:{key}:{status}")
                    summary["ok"] = False
            elif apply_actions:
                self._cards.pop(key, None)

        summary["tracked_count"] = len(self._cards)
        return summary
