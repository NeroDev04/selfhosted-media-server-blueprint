"""Optional generic webhook notifier (disabled unless URL is explicitly configured)."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from .http_client import _NO_REDIRECT_NO_PROXY_OPENER, parse_retry_after, sanitize_text

RATE_LIMIT_MAX_COOLDOWN_SEC = 60.0


def build_payload(
    title: str,
    lines: list[str],
    *,
    severity: str = "info",
    notify_format: str = "generic",
    source: str = "mediaserver-template",
    lang: str = "en",
    card_style: str = "modern",
) -> dict[str, Any]:
    """Build either a generic JSON webhook payload or a Discord webhook embed."""
    clean_lines = [sanitize_text(line) for line in lines]
    clean_title = sanitize_text(title)
    if notify_format.lower() == "discord":
        from .sync_cards import _format_discord_status_embed

        return _format_discord_status_embed(
            clean_title,
            clean_lines,
            severity=severity,
            source=source,
            lang=lang,
            card_style=card_style,
        )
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
        lang: str = "en",
        card_style: str = "modern",
    ) -> None:
        from .sync_cards import normalize_discord_card_style

        self.webhook_url = webhook_url.strip()
        self.notify_format = notify_format
        self.timeout = timeout
        self.source = source
        self.lang = lang if lang in ("en", "de") else "en"
        self.card_style = normalize_discord_card_style(card_style)
        self._lock = threading.Lock()
        self._cooldown_until = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.webhook_url)

    def send(
        self,
        title: str,
        lines: list[str],
        *,
        severity: str = "info",
        lang: str | None = None,
        card_style: str | None = None,
        banner_bytes: bytes | None = None,
        banner_alt: str = "",
    ) -> tuple[bool, str]:
        if not self.enabled:
            return False, "disabled"
        with self._lock:
            now = time.monotonic()
            if now < self._cooldown_until:
                return False, "rate_limited"
        from .sync_cards import normalize_discord_card_style

        eff_lang = self.lang if lang is None else (lang if lang in ("en", "de") else "en")
        eff_style = self.card_style if card_style is None else normalize_discord_card_style(card_style)
        payload = build_payload(
            title,
            lines,
            severity=severity,
            notify_format=self.notify_format,
            source=self.source,
            lang=eff_lang,
            card_style=eff_style,
        )
        use_banner = (
            self.notify_format.lower() == "discord"
            and eff_style == "modern"
            and bool(banner_bytes)
            and isinstance(payload.get("embeds"), list)
            and bool(payload["embeds"])
        )
        if use_banner and banner_bytes is not None:
            from .sync_banners import BANNER_FILENAME, BANNER_MIME, encode_multipart_payload

            mp_payload = {
                **payload,
                "embeds": [
                    {
                        **{k: v for k, v in payload["embeds"][0].items() if k not in ("thumbnail", "author")},
                        "image": {"url": f"attachment://{BANNER_FILENAME}"},
                    }
                ],
                "attachments": [
                    {"id": 0, "filename": BANNER_FILENAME, "description": sanitize_text(banner_alt or title)[:1024]}
                ],
            }
            body, ctype = encode_multipart_payload(
                mp_payload,
                filename=BANNER_FILENAME,
                image_bytes=banner_bytes,
                mime=BANNER_MIME,
            )
            req = urllib.request.Request(
                self.webhook_url,
                data=body,
                headers={"Content-Type": ctype, "User-Agent": f"{self.source}/1.0"},
                method="POST",
            )
            try:
                with _NO_REDIRECT_NO_PROXY_OPENER.open(req, timeout=self.timeout) as resp:
                    if 200 <= resp.status < 300:
                        return True, "sent"
                    if 300 <= resp.status < 400:
                        return False, "redirect_rejected"
                    if resp.status not in (400, 413):
                        return False, f"http_{resp.status}"
            except urllib.error.HTTPError as exc:
                if 300 <= exc.code < 400:
                    return False, "redirect_rejected"
                if exc.code == 429:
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
                    with self._lock:
                        self._cooldown_until = time.monotonic() + retry_after
                    return False, "http_429"
                if exc.code not in (400, 413):
                    return False, f"http_{exc.code}"
                # Fall back once to text-only JSON embed if Discord rejects attachment.
            except Exception as exc:
                return False, sanitize_text(type(exc).__name__)
        req = urllib.request.Request(
            self.webhook_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": f"{self.source}/1.0"},
            method="POST",
        )
        try:
            with _NO_REDIRECT_NO_PROXY_OPENER.open(req, timeout=self.timeout) as resp:
                if 200 <= resp.status < 300:
                    return True, "sent"
                if 300 <= resp.status < 400:
                    return False, "redirect_rejected"
                return False, f"http_{resp.status}"
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                return False, "redirect_rejected"
            if exc.code == 429:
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
                with self._lock:
                    self._cooldown_until = time.monotonic() + retry_after
                return False, "http_429"
            return False, f"http_{exc.code}"
        except Exception as exc:
            return False, sanitize_text(type(exc).__name__)
