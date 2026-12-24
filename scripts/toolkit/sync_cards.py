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


def render_progress_bar(pct: float, *, length: int = 12) -> str:
    clamped = max(0.0, min(100.0, float(pct)))
    filled = int(round(length * (clamped / 100.0)))
    return f"{'#' * filled}{'-' * (length - filled)}"


def format_size_mb(size_mb: float) -> str:
    if size_mb >= 1024.0:
        return f"{size_mb / 1024.0:.2f} GiB"
    return f"{max(0.0, size_mb):.1f} MiB"


def extract_quality_label(title: str, *, quality_name: str = "", resolution: int = 0) -> str:
    """Build a concise technical quality tag without private/group tokens."""
    low = f"{quality_name} {title}".lower()
    parts: list[str] = []
    if resolution == 2160 or any(tok in low for tok in ("2160p", "2160", "4k", "uhd")):
        parts.append("2160p")
    elif resolution == 1080 or "1080" in low:
        parts.append("1080p")
    elif resolution == 720 or "720" in low:
        parts.append("720p")

    if RE_DOLBY_VISION.search(title):
        parts.append("Dolby Vision")
    elif RE_HDR.search(title):
        parts.append("HDR")

    if RE_HEVC.search(title):
        parts.append("HEVC")
    elif RE_H264.search(title):
        parts.append("H.264")

    return " / ".join(parts) if parts else (sanitize_text(quality_name) or "unknown")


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
) -> dict[str, Any]:
    """Format a card for generic JSON webhooks or opt-in Discord embeds."""
    severity = str(card.get("severity", "info")).lower()
    title = sanitize_text(card.get("title", "Event"))
    lines = [sanitize_text(line) for line in card.get("lines", [])]
    if notify_format.lower() == "discord":
        colors = {"ok": 0x25C58C, "info": 0x22C5DC, "warn": 0xF89544, "error": 0xF05264}
        return {
            "embeds": [
                {
                    "title": title[:256],
                    "description": "\n".join(lines)[:3800],
                    "color": colors.get(severity, 0x8292A8),
                    "footer": {"text": source[:100]},
                }
            ],
            "allowed_mentions": {"parse": []},
        }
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

    def should_emit(self, dedup_key: str, *, now: float | None = None) -> bool:
        ts = time.time() if now is None else now
        self._prune(ts)
        prev = self._seen.get(dedup_key)
        if prev is not None and (ts - prev) < self.dedup_ttl_sec:
            return False
        self._seen[dedup_key] = ts
        return True

    def _prune(self, now: float) -> None:
        cutoff = now - max(self.dedup_ttl_sec, 60.0)
        for key in list(self._seen):
            if self._seen[key] < cutoff:
                self._seen.pop(key, None)
