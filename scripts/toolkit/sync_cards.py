"""Neutral event and progress card rendering (secret-safe, mock/dry-run ready)."""

from __future__ import annotations

import re
import time
from typing import Any

from .http_client import sanitize_text

RE_DOLBY_VISION = re.compile(r"\b(DV|DOLBY[\s._-]?VISION|DOVI)\b", re.IGNORECASE)
RE_HDR = re.compile(r"\b(HDR|HDR10|HDR10PLUS)\b", re.IGNORECASE)
RE_HEVC = re.compile(r"\b(HEVC|H265|H\.265|X265)\b", re.IGNORECASE)
RE_H264 = re.compile(r"\b(H264|H\.264|X264|AVC)\b", re.IGNORECASE)


DISCORD_CARD_STYLES: tuple[str, ...] = ("modern", "classic")
DEFAULT_DISCORD_CARD_STYLE = "modern"

DISCORD_SEVERITY_COLORS: dict[str, int] = {
    "ok": 0x25C58C,
    "info": 0x22C5DC,
    "warn": 0xF89544,
    "error": 0xF05264,
    "unknown": 0x8292A8,
}

_CLASSIC_SEVERITY_COLORS: dict[str, int] = {
    "ok": 0x22C55E,
    "info": 0x22C5DC,
    "warn": 0xF59E0B,
    "error": 0xEF4444,
    "unknown": 0x8B95A5,
}

_SEVERITY_EYEBROWS: dict[str, dict[str, str]] = {
    "en": {
        "ok": "✓ STATUS  ·  OK",
        "info": "● STATUS  ·  INFO",
        "warn": "▲ STATUS  ·  WARNING",
        "error": "✕ STATUS  ·  ACTION NEEDED",
        "unknown": "? STATUS  ·  UNKNOWN",
    },
    "de": {
        "ok": "✓ STATUS  ·  OK",
        "info": "● STATUS  ·  INFO",
        "warn": "▲ STATUS  ·  WARNUNG",
        "error": "✕ STATUS  ·  PRÜFUNG NÖTIG",
        "unknown": "? STATUS  ·  UNBEKANNT",
    },
}

_CLASSIC_EYEBROWS: dict[str, dict[str, str]] = {
    "en": {
        "ok": "OK",
        "info": "INFO",
        "warn": "WARNING",
        "error": "ERROR",
        "unknown": "UNKNOWN",
    },
    "de": {
        "ok": "OK",
        "info": "INFO",
        "warn": "WARNUNG",
        "error": "FEHLER",
        "unknown": "UNBEKANNT",
    },
}


def normalize_discord_card_style(style: str | None) -> str:
    """Validate and normalize Discord card style ('modern' default or 'classic')."""
    if style is None or not str(style).strip():
        return DEFAULT_DISCORD_CARD_STYLE
    val = str(style).strip().lower()
    if val not in DISCORD_CARD_STYLES:
        raise ValueError(f"DISCORD_CARD_STYLE must be 'modern' or 'classic' (got {sanitize_text(val)[:32]!r}).")
    return val


def render_progress_bar(pct: float, *, length: int = 12, style: str = "ascii") -> str:
    clamped = max(0.0, min(100.0, float(pct)))
    filled = int(round(length * (clamped / 100.0)))
    if style == "slim":
        return f"{'▰' * filled}{'▱' * (length - filled)}"
    if style == "block":
        return f"{'█' * filled}{'░' * (length - filled)}"
    return f"{'#' * filled}{'-' * (length - filled)}"


def truncate_card_title(text: str, *, max_len: int = 96) -> str:
    """Truncate sanitized titles cleanly at a word boundary for card readability."""
    clean = sanitize_text(text)
    if len(clean) <= max_len:
        return clean
    clipped = clean[: max_len - 1].rstrip()
    if " " in clipped[max_len // 2 :]:
        clipped = clipped.rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{clipped}…"


def _format_discord_status_embed(
    title: str,
    lines: list[str],
    *,
    severity: str,
    source: str,
    lang: str = "en",
    card_style: str = DEFAULT_DISCORD_CARD_STYLE,
) -> dict[str, Any]:
    """Build a structured, accessible Discord embed shared by status/event cards."""
    style = normalize_discord_card_style(card_style)
    sev = severity.lower() if severity.lower() in DISCORD_SEVERITY_COLORS else "info"
    palette = DISCORD_SEVERITY_COLORS if style == "modern" else _CLASSIC_SEVERITY_COLORS
    eyebrow_src = _SEVERITY_EYEBROWS if style == "modern" else _CLASSIC_EYEBROWS
    eyebrows = eyebrow_src.get(lang, eyebrow_src["en"])
    clean_lines = [sanitize_text(line) for line in lines if sanitize_text(line)]

    fields: list[dict[str, Any]] = []
    narrative: list[str] = []
    for line in clean_lines:
        if ":" in line and len(fields) < 6:
            k, v = line.split(":", 1)
            fk, fv = k.strip()[:48], v.strip()[:256]
            if fk and fv and len(fk) <= 28 and not fk.lower().startswith(("http", "https")):
                is_short = len(fv) <= 32 and "://" not in fv and "\n" not in fv
                fields.append({"name": fk, "value": fv, "inline": is_short})
                continue
        narrative.append(line)

    # Keep field grids balanced and avoid squeezing long values into 1/3 columns.
    if fields and (len(fields) not in (2, 3, 6) or any(not f["inline"] for f in fields)):
        for f in fields:
            f["inline"] = False

    # Never duplicate key/value fields inside description.
    if narrative:
        if style == "modern" and sev in ("warn", "error", "unknown"):
            description = "\n".join(f"> {n}" for n in narrative)
        else:
            description = "\n".join(narrative)
    elif fields:
        description = ""
    else:
        description = "\n".join(clean_lines)

    footer_label = "Status-Hinweis" if lang == "de" else "Status Notice"
    sep = "  ·  " if style == "modern" else " · "
    embed: dict[str, Any] = {
        "author": {"name": eyebrows.get(sev, eyebrows["info"])},
        "title": truncate_card_title(title or "Event")[:256],
        "color": palette.get(sev, palette["unknown"]),
        "footer": {"text": f"{sanitize_text(source)[:64]}{sep}{footer_label}"[:100]},
    }
    if description:
        embed["description"] = description[:3800]
    if fields:
        embed["fields"] = fields
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def format_size_mb(size_mb: float, lang: str = "en") -> str:
    if size_mb >= 1024.0:
        out = f"{size_mb / 1024.0:.2f} GiB"
    else:
        out = f"{max(0.0, size_mb):.1f} MiB"
    return out.replace(".", ",") if lang == "de" else out


_RE_QUALITY_RES_API = re.compile(r"(?<![a-z0-9])(2160p|2160|4k|uhd|1080p|1080|720p|720)(?![a-z0-9])", re.IGNORECASE)
_RE_QUALITY_RES_TITLE = re.compile(r"(?<![a-z0-9])(2160p|4k|uhd|1080p|720p)(?![a-z0-9])", re.IGNORECASE)


def _resolution_label(tok: str) -> str:
    low = tok.lower()
    if low in ("2160p", "2160", "4k", "uhd"):
        return "2160p"
    if low in ("1080p", "1080"):
        return "1080p"
    return "720p"


def extract_quality_label(title: str, *, quality_name: str = "", resolution: int = 0) -> str:
    """Build a concise technical quality tag, prioritizing explicit API metadata over filename hints."""
    res_int = resolution if (isinstance(resolution, int) and not isinstance(resolution, bool) and resolution > 0) else 0
    q_name_clean = str(quality_name or "").strip()
    title_str = str(title or "")
    parts: list[str] = []
    if res_int == 2160:
        parts.append("2160p")
    elif res_int == 1080:
        parts.append("1080p")
    elif res_int == 720:
        parts.append("720p")
    elif res_int == 0:
        api_labels = {_resolution_label(tok) for tok in _RE_QUALITY_RES_API.findall(q_name_clean)}
        if len(api_labels) == 1:
            parts.append(next(iter(api_labels)))
        elif not api_labels and (not q_name_clean or q_name_clean.lower() == "unknown"):
            title_labels = {_resolution_label(tok) for tok in _RE_QUALITY_RES_TITLE.findall(title_str)}
            if len(title_labels) == 1:
                parts.append(next(iter(title_labels)))

    if RE_DOLBY_VISION.search(title_str):
        parts.append("Dolby Vision")
    elif RE_HDR.search(title_str):
        parts.append("HDR")

    if RE_HEVC.search(title_str):
        parts.append("HEVC")
    elif RE_H264.search(title_str):
        parts.append("H.264")

    if parts:
        if res_int not in (0, 720, 1080, 2160) and q_name_clean and not any(p in ("2160p", "1080p", "720p") for p in parts):
            return " / ".join([sanitize_text(q_name_clean), *parts])
        return " / ".join(parts)
    return sanitize_text(q_name_clean) or "unknown"


def build_progress_card(
    title: str,
    *,
    stage: str,
    progress_pct: float = 0.0,
    size_mb: float = 0.0,
    quality: str = "",
    detail: str = "",
    severity: str = "info",
) -> dict[str, Any]:
    """Create a neutral, sanitized progress card dict suitable for JSON, text, or webhooks."""
    pct = max(0.0, min(100.0, float(progress_pct)))
    lines = [
        f"Stage: {sanitize_text(stage)}",
        f"Progress: [{render_progress_bar(pct)}] {pct:.0f}%",
    ]
    if size_mb > 0:
        lines.append(f"Size: {format_size_mb(size_mb)}")
    if quality:
        lines.append(f"Format: {sanitize_text(quality)}")
    if detail:
        lines.append(sanitize_text(detail))
    return {
        "kind": "progress",
        "severity": severity.lower(),
        "title": sanitize_text(title),
        "stage": sanitize_text(stage),
        "progress_pct": round(pct, 1),
        "progress_bar": render_progress_bar(pct),
        "quality": sanitize_text(quality),
        "lines": lines,
    }


def build_event_card(
    event_type: str,
    title: str,
    lines: list[str],
    *,
    severity: str = "info",
) -> dict[str, Any]:
    """Create a neutral, sanitized event card dict."""
    return {
        "kind": "event",
        "event_type": sanitize_text(event_type),
        "severity": severity.lower(),
        "title": sanitize_text(title),
        "lines": [sanitize_text(line) for line in lines],
    }


def card_to_markdown(card: dict[str, Any]) -> str:
    """Render any event/progress card as plain Markdown."""
    header = f"**[{str(card.get('severity', 'info')).upper()}] {card.get('title', 'Event')}**"
    body = "\n".join(f"- {line}" for line in card.get("lines", []))
    return f"{header}\n{body}" if body else header


def card_to_webhook_payload(
    card: dict[str, Any],
    *,
    notify_format: str = "generic",
    source: str = "media-sync",
    lang: str = "en",
    card_style: str = DEFAULT_DISCORD_CARD_STYLE,
) -> dict[str, Any]:
    """Format a card for generic JSON webhooks or opt-in Discord embeds."""
    severity = str(card.get("severity", "info")).lower()
    title = sanitize_text(card.get("title", "Event"))
    lines = [sanitize_text(line) for line in card.get("lines", [])]
    if notify_format.lower() == "discord":
        return _format_discord_status_embed(
            title,
            lines,
            severity=severity,
            source=source,
            lang=lang,
            card_style=card_style,
        )
    return {
        "source": source,
        "kind": str(card.get("kind", "event")),
        "severity": severity,
        "title": title,
        "lines": lines,
    }


class CardTracker:
    """Deduplicates emitted event cards across repeated polling cycles."""

    def __init__(self, *, dedup_ttl_sec: float = 600.0) -> None:
        self.dedup_ttl_sec = max(0.0, float(dedup_ttl_sec))
        self._seen: dict[str, float] = {}

    def load(self, data: dict[str, Any] | None) -> None:
        if isinstance(data, dict):
            self._seen = {str(k): float(v) for k, v in data.items() if isinstance(v, (int, float))}

    def export(self) -> dict[str, float]:
        return dict(self._seen)

    def should_emit(
        self,
        dedup_key: str,
        *,
        now: float | None = None,
        ttl_override: float | None = None,
    ) -> bool:
        ts = time.time() if now is None else now
        self._prune(ts)
        eff_ttl = self.dedup_ttl_sec if ttl_override is None else max(0.0, float(ttl_override))
        prev = self._seen.get(dedup_key)
        if prev is not None and (ts - prev) < eff_ttl:
            return False
        self._seen[dedup_key] = ts
        return True

    def forget(self, dedup_key: str) -> None:
        self._seen.pop(dedup_key, None)

    def _prune(self, now: float) -> None:
        cutoff = now - max(self.dedup_ttl_sec, 60.0)
        for key in list(self._seen):
            if self._seen[key] < cutoff:
                self._seen.pop(key, None)
