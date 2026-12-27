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

from .http_client import sanitize_text
from .media_titles import extract_canonical_title, normalize_title
from .sync_cards import extract_quality_label, format_size_mb, render_progress_bar, truncate_card_title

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

_STAGE_EYEBROWS: dict[str, dict[str, str]] = {
    "en": {
        "downloading": "DOWNLOADING  ·  ACTIVE",
        "queued": "QUEUED  ·  WAITING",
        "pending": "PENDING  ·  WAITING",
        "paused": "PAUSED  ·  ON HOLD",
        "importing": "IMPORTING  ·  PROCESSING",
        "indexing": "INDEXING  ·  PROCESSING",
        "completed": "COMPLETED  ·  DONE",
        "failed": "FAILED  ·  ACTION NEEDED",
        "unknown": "UNKNOWN  ·  API UNAVAILABLE",
    },
    "de": {
        "downloading": "DOWNLOAD LÄUFT  ·  AKTIV",
        "queued": "WARTESCHLANGE  ·  WARTET",
        "pending": "AUSSTEHEND  ·  WARTET",
        "paused": "PAUSIERT  ·  ANGEHALTEN",
        "importing": "IMPORTIERT  ·  VERARBEITUNG",
        "indexing": "INDIZIERUNG  ·  VERARBEITUNG",
        "completed": "ABGESCHLOSSEN  ·  FERTIG",
        "failed": "FEHLGESCHLAGEN  ·  PRÜFUNG NÖTIG",
        "unknown": "UNBEKANNT  ·  API NICHT ERREICHBAR",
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

_PROGRESS_BAR_LEN = 16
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
        "importing": "Importiert",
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
        "arr_importing": "Import in progress.",
        "api_unavailable": "Queue API unavailable; status unknown.",
    },
    "de": {
        "left_queue": "Aktive Download-Warteschlange verlassen.",
        "sab_failed": "Download fehlgeschlagen (lokalen SABnzbd-Verlauf prüfen).",
        "sab_pending": "Download-Nachbearbeitung ausstehend.",
        "arr_failed": "Import fehlgeschlagen oder blockiert (lokale *arr-Warteschlange prüfen).",
        "arr_pending": "Import wartet auf Prüfung in der *arr-Warteschlange.",
        "arr_importing": "Import läuft.",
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
    eta: str = "",
    quality: str = "",
    detail: str = "",
    poster_url: str = "",
    allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
    resolve_poster_dns: bool = True,
    poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
    source: str = "media-sync",
    lang: str = "en",
) -> dict[str, Any]:
    """Render a neutral, data-minimal, hierarchically structured Discord live card."""
    eff_lang = lang if lang in ("en", "de") else "en"
    pct = max(0.0, min(100.0, float(progress_pct)))
    stage_clean = sanitize_text(stage or "Downloading")[:48]
    stage_key = stage_clean.lower()
    stage_display = _localize_stage(stage_clean, eff_lang)
    glyph = _STAGE_GLYPHS.get(stage_key, "●")
    eyebrows = _STAGE_EYEBROWS.get(eff_lang, _STAGE_EYEBROWS["en"])
    eyebrow = f"{glyph} {eyebrows.get(stage_key, stage_display.upper())}"

    if eff_lang == "de":
        lbl_stage, lbl_prog, lbl_last, lbl_size, lbl_hint = "Status", "Fortschritt", "Zuletzt bekannt", "Größe", "Hinweis"
        footer_text = f"{sanitize_text(source)[:64]}  ·  Live-Status"
    else:
        lbl_stage, lbl_prog, lbl_last, lbl_size, lbl_hint = "Stage", "Progress", "Last Known", "Size", "Next Step"
        footer_text = f"{sanitize_text(source)[:64]}  ·  Live Status"

    pct_txt = _format_pct(pct, eff_lang)
    bar = render_progress_bar(pct, length=_PROGRESS_BAR_LEN, style="block")
    desc_lines = [f"**{stage_display}**  ·  `{bar}`  **{pct_txt}**"]

    meta_parts: list[str] = []
    if size_mb > 0:
        meta_parts.append(f"{lbl_size}: **{format_size_mb(size_mb)}**")
    if meta_parts:
        desc_lines.append("  ·  ".join(meta_parts))

    clean_detail = sanitize_text(detail)[:240]
    if clean_detail:
        desc_lines.append(f"> {clean_detail}")

    fields: list[dict[str, Any]] = []
    hint_msg = _ACTION_HINTS.get(eff_lang, _ACTION_HINTS["en"]).get(stage_key, "")
    if hint_msg:
        # Error / unknown cards stay calm and focused: hero bar + blockquote + one clear action hint.
        if stage_key == "unknown":
            fields.append({"name": lbl_last, "value": pct_txt, "inline": True})
        fields.append({"name": lbl_hint, "value": hint_msg, "inline": False})
    else:
        # Keep inline metadata strictly <= 3 balanced columns (zero orphan 4th row).
        fields.append({"name": lbl_stage, "value": stage_display, "inline": True})
        if eta:
            fields.append({"name": "ETA", "value": sanitize_text(eta)[:24], "inline": True})
        else:
            fields.append({"name": lbl_prog, "value": pct_txt, "inline": True})
        if quality:
            fields.append({"name": "Format", "value": sanitize_text(quality)[:64], "inline": True})

    embed: dict[str, Any] = {
        "author": {"name": eyebrow[:256]},
        "title": truncate_card_title(title or "Media item")[:256] or "Media item",
        "description": "\n".join(desc_lines)[:3800],
        "color": _STAGE_COLORS.get(stage_key, 0x8B95A5),
        "fields": fields,
        "footer": {"text": footer_text[:100]},
    }
    safe_poster = validate_poster_url(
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
    max_items: int = 8,
    poster_url: str = "",
    allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
    resolve_poster_dns: bool = True,
    poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
) -> dict[str, Any]:
    """Render a compact multi-item Discord Panorama summary embed (read-only, data-minimal)."""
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
        color = _STAGE_COLORS["failed"]
        hdr_glyph = "✕"
    elif counts["unknown"] > 0:
        color = _STAGE_COLORS["unknown"]
        hdr_glyph = "?"
    elif counts["importing"] > 0 or counts["paused"] > 0:
        color = _STAGE_COLORS["importing"]
        hdr_glyph = "◆"
    elif counts["downloading"] > 0:
        color = _STAGE_COLORS["downloading"]
        hdr_glyph = "●"
    elif counts["completed"] > 0:
        color = _STAGE_COLORS["completed"]
        hdr_glyph = "✓"
    else:
        color = _STAGE_COLORS["pending"]
        hdr_glyph = "○"

    if eff_lang == "de":
        eyebrow = f"{hdr_glyph} PANORAMA  ·  ÜBERSICHT"
        eff_title = truncate_card_title(title or "Aktive Medien-Warteschlange")
        empty_txt = "Derzeit keine aktiven oder offenen Einträge."
        more_tpl = "… und {n} weitere Einträge"
        footer_text = f"{sanitize_text(source)[:64]}  ·  Panorama"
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
        eyebrow = f"{hdr_glyph} PANORAMA  ·  OVERVIEW"
        eff_title = truncate_card_title(title or "Active Media Queue")
        empty_txt = "No active or tracked items right now."
        more_tpl = "… and {n} more items"
        footer_text = f"{sanitize_text(source)[:64]}  ·  Panorama"
        lbl_map = [
            ("downloading", "Active"),
            ("importing", "Importing"),
            ("pending", "Pending"),
            ("paused", "Paused"),
            ("completed", "Done"),
            ("failed", "Failed"),
            ("unknown", "Unknown"),
        ]

    fields = [
        {"name": lbl, "value": str(counts[k]), "inline": True}
        for k, lbl in lbl_map
        if counts[k] > 0
    ]

    lines: list[str] = []
    cap = max(1, int(max_items))
    for it in clean_items[:cap]:
        st_raw = sanitize_text(it.get("stage") or "Downloading")
        sk = st_raw.lower()
        glyph = _STAGE_GLYPHS.get(sk, "●")
        st_disp = _localize_stage(st_raw, eff_lang)
        pct = max(0.0, min(100.0, float(it.get("progress_pct") or 0.0)))
        bar = render_progress_bar(pct, length=_PANORAMA_BAR_LEN, style="block")
        name = truncate_card_title(str(it.get("title") or "Media item"), max_len=48)
        size_mb = float(it.get("size_mb") or 0.0)
        suffix = f" · {format_size_mb(size_mb)}" if size_mb > 0 else ""
        lines.append(f"{glyph} **{name}**\n`{bar}` {_format_pct(pct, eff_lang)} · {st_disp}{suffix}")

    if not lines:
        description = empty_txt
    else:
        if len(clean_items) > cap:
            lines.append(more_tpl.format(n=len(clean_items) - cap))
        description = "\n\n".join(lines)

    embed: dict[str, Any] = {
        "author": {"name": eyebrow[:256]},
        "title": eff_title[:256],
        "description": description[:3800],
        "color": color,
        "footer": {"text": footer_text[:100]},
    }
    if fields:
        embed["fields"] = fields

    safe_poster = validate_poster_url(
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
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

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

    def _request(self, method: str, url: str, payload: Optional[dict[str, Any]] = None) -> tuple[Optional[int], Any, str]:
        if self._in_cooldown():
            return 429, None, "rate_limited"
        headers = {"User-Agent": f"{self.source}/1.0"}
        data: Optional[bytes] = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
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
                retry_after = 5.0
                raw_ra = exc.headers.get("Retry-After") if exc.headers else None
                if raw_ra:
                    try:
                        retry_after = max(1.0, min(float(raw_ra), RATE_LIMIT_MAX_COOLDOWN_SEC))
                    except ValueError:
                        pass
                self._cooldown_until = self._time() + retry_after
                return 429, None, "http_429"
            if status >= 500:
                self._apply_error_backoff()
            return status, None, f"http_{status}"
        except Exception as exc:
            self._apply_error_backoff()
            return None, None, self._safe_err(type(exc).__name__)

    def create_message(self, payload: dict[str, Any]) -> tuple[Optional[str], str]:
        valid, reason = self.is_valid()
        if not valid:
            return None, f"invalid_webhook:{reason}"
        url = self._url_with_query(query="wait=true")
        status, body, err = self._request("POST", url, payload)
        if status is not None and 200 <= status < 300 and isinstance(body, dict) and body.get("id"):
            return str(body["id"]), "created"
        if status is not None and 200 <= status < 300:
            return None, "created_no_id"
        return None, err

    def edit_message(self, message_id: str, payload: dict[str, Any]) -> tuple[bool, str]:
        valid, reason = self.is_valid()
        if not valid:
            return False, f"invalid_webhook:{reason}"
        safe_id = urllib.parse.quote(str(message_id), safe="")
        url = self._url_with_query(suffix=f"/messages/{safe_id}")
        status, _, err = self._request("PATCH", url, payload)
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
        raw_status = str(slot.get("status") or "Downloading").strip()
        out.append(
            {
                "key": key,
                "title": display_name,
                "stage": raw_status,
                "progress_pct": pct,
                "size_mb": size_mb,
                "eta": format_eta(slot.get("timeleft")),
                "quality": extract_quality_label(raw_name),
                "poster_url": "" if minimize_data else str(slot.get("poster_url") or ""),
            }
        )
    return out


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
        self._cards: dict[str, dict[str, Any]] = {}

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
            payload = build_live_embed_payload(
                title=str(item.get("title") or "Download"),
                stage=stage,
                progress_pct=item_pct,
                size_mb=float(item.get("size_mb") or 0.0),
                eta=str(item.get("eta") or ""),
                quality=str(item.get("quality") or ""),
                detail=str(item.get("detail") or ""),
                poster_url=str(item.get("poster_url") or ""),
                allowed_poster_hosts=self.allowed_poster_hosts,
                resolve_poster_dns=self.resolve_poster_dns,
                poster_resolver_fn=self.poster_resolver_fn,
                source=self.source,
                lang=self.lang,
            )
            fp = _payload_fingerprint(payload)
            entry = self._cards.get(key)

            if entry is None or not entry.get("message_id"):
                if creates_this_cycle >= self.max_creates_per_cycle:
                    summary["actions"].append({"key": key, "op": "deferred_burst_cap", "stage": stage})
                    continue
                creates_this_cycle += 1
                summary["actions"].append({"key": key, "op": "create", "stage": stage})
                if apply_actions:
                    msg_id, status = self.transport.create_message(payload)
                    if msg_id:
                        self._cards[key] = {
                            "message_id": msg_id,
                            "fingerprint": fp,
                            "stage": stage.lower(),
                            "last_pct": item_pct,
                            "updated_at": now,
                            "title": sanitize_text(item.get("title") or "")[:120],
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
                ok, status = self.transport.edit_message(str(entry["message_id"]), payload)
                if ok:
                    entry.update({"fingerprint": fp, "stage": stage.lower(), "last_pct": item_pct, "updated_at": now})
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
            final_payload = build_live_embed_payload(
                title=str(entry.get("title") or key),
                stage=term_stage,
                progress_pct=term_pct,
                detail=term_detail,
                source=self.source,
                lang=self.lang,
            )
            op_name = "complete" if term_key == "completed" else term_key
            summary["actions"].append({"key": key, "op": op_name, "stage": term_stage})
            if apply_actions and msg_id:
                ok, status = self.transport.edit_message(msg_id, final_payload)
                if ok:
                    entry.update(
                        {
                            "fingerprint": _payload_fingerprint(final_payload),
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
