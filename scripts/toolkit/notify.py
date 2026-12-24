"""Optional generic webhook notifier (disabled unless URL is explicitly configured)."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from .http_client import sanitize_text

RATE_LIMIT_MAX_COOLDOWN_SEC = 60.0


def build_payload(
    title: str,
    lines: list[str],
    *,
    severity: str = "info",
    notify_format: str = "generic",
    source: str = "mediaserver-template",
) -> dict[str, Any]:
    """Build either a generic JSON webhook payload or a Discord webhook embed."""
    clean_lines = [sanitize_text(line) for line in lines]
    clean_title = sanitize_text(title)
    if notify_format.lower() == "discord":
        color_map = {
            "ok": 0x25C58C,
            "info": 0x22C5DC,
            "warn": 0xF89544,
            "error": 0xF05264,
        }
        return {
            "embeds": [
                {
                    "title": clean_title[:256],
                    "description": "\n".join(clean_lines)[:3800],
                    "color": color_map.get(severity.lower(), 0x8292A8),
                    "footer": {"text": source[:100]},
                }
            ],
            "allowed_mentions": {"parse": []},
        }
    return {
        "source": source,
        "severity": severity.lower(),
        "title": clean_title,
        "lines": clean_lines,
    }


class WebhookNotifier:
    """Thread-safe optional webhook sender with HTTP 429 cooldown protection."""

    def __init__(
        self,
        webhook_url: str = "",
        *,
        notify_format: str = "generic",
        timeout: float = 10.0,
        source: str = "mediaserver-template",
    ) -> None:
        self.webhook_url = webhook_url.strip()
        self.notify_format = notify_format
        self.timeout = timeout
        self.source = source
        self._lock = threading.Lock()
        self._cooldown_until = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.webhook_url)

    def send(self, title: str, lines: list[str], *, severity: str = "info") -> tuple[bool, str]:
        if not self.enabled:
            return False, "disabled"
        with self._lock:
            now = time.monotonic()
            if now < self._cooldown_until:
                return False, "rate_limited"
        payload = build_payload(
            title,
            lines,
            severity=severity,
            notify_format=self.notify_format,
            source=self.source,
        )
        req = urllib.request.Request(
            self.webhook_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": f"{self.source}/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if 200 <= resp.status < 300:
                    return True, "sent"
                return False, f"http_{resp.status}"
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                retry_after = 5.0
                raw_ra = exc.headers.get("Retry-After") if exc.headers else None
                if raw_ra:
                    try:
                        retry_after = max(1.0, min(float(raw_ra), RATE_LIMIT_MAX_COOLDOWN_SEC))
                    except ValueError:
                        pass
                with self._lock:
                    self._cooldown_until = time.monotonic() + retry_after
                return False, "http_429"
            return False, f"http_{exc.code}"
        except Exception as exc:
            return False, sanitize_text(type(exc).__name__)
