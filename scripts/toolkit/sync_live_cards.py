"""Opt-in live-updated neutral Discord progress cards (edit-in-place, rate-limit safe).

Design & safety guarantees:
  - Disabled by default (`MEDIA_SYNC_LIVE_CARDS_ENABLED=false`).
  - Zero network calls unless enabled=True, apply_mode=True, and a valid webhook URL is set.
  - Neutral embeds only (no branded banners, no third-party assets, no user mentions).
  - Secret-safe: webhook tokens, API keys, and URL credentials are never echoed.
  - Optional poster thumbnails allow `https://` public URLs only (no private/loopback IPs).
  - Handles HTTP 429 `Retry-After` cooldowns and HTTP 404 deleted-message recovery.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import time
from typing import Any, Callable, Optional
import urllib.error
import urllib.parse
import urllib.request

from .http_client import sanitize_text
from .media_titles import normalize_title
from .sync_cards import extract_quality_label, format_size_mb, render_progress_bar

RATE_LIMIT_MAX_COOLDOWN_SEC = 60.0

_STAGE_COLORS: dict[str, int] = {
    "downloading": 0x22C5DC,
    "queued": 0x8292A8,
    "paused": 0xF89544,
    "indexing": 0xF89544,
    "completed": 0x25C58C,
    "failed": 0xF05264,
}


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


def validate_webhook_url(url: str, *, allow_loopback_http: bool = False) -> tuple[bool, str]:
    """Validate webhook URL scheme and reject embedded credentials."""
    raw = (url or "").strip()
    if not raw:
        return False, "empty"
    parsed = urllib.parse.urlparse(raw)
    if parsed.username or parsed.password:
        return False, "embedded_credentials_rejected"
    host = (parsed.hostname or "").lower()
    if not host:
        return False, "missing_host"
    if parsed.scheme == "https":
        return True, "ok"
    if allow_loopback_http and parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return True, "ok"
    return False, "https_required"


def validate_poster_url(url: str) -> str:
    """Allow safe https:// public thumbnail URLs only; return empty string otherwise."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return ""
    host = (parsed.hostname or "").lower()
    if not host or host == "localhost" or host.endswith(".local") or host.endswith(".invalid"):
        return ""
    if _is_non_public_ip(host):
        return ""
    return raw


def format_eta(timeleft: Any) -> str:
    """Normalize SABnzbd-style timeleft strings into a concise neutral ETA label."""
    text = str(timeleft or "").strip()
    if not text or text in ("0:00:00", "00:00:00", "-"):
        return ""
    return sanitize_text(text)[:24]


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
    source: str = "media-sync",
) -> dict[str, Any]:
    """Render a neutral, data-minimal Discord webhook payload for a live progress card."""
    pct = max(0.0, min(100.0, float(progress_pct)))
    stage_clean = sanitize_text(stage or "Downloading")[:48]
    stage_key = stage_clean.lower()
    lines = [
        f"Stage: **{stage_clean}**",
        f"Progress: `[{render_progress_bar(pct)}]` {pct:.0f}%",
    ]
    if size_mb > 0:
        lines.append(f"Size: {format_size_mb(size_mb)}")
    if eta:
        lines.append(f"ETA: {sanitize_text(eta)[:24]}")
    if quality:
        lines.append(f"Format: {sanitize_text(quality)[:64]}")
    if detail:
        lines.append(sanitize_text(detail)[:240])

    embed: dict[str, Any] = {
        "title": sanitize_text(title)[:256] or "Media item",
        "description": "\n".join(lines)[:3800],
        "color": _STAGE_COLORS.get(stage_key, 0x8292A8),
        "footer": {"text": sanitize_text(source)[:100]},
    }
    safe_poster = validate_poster_url(poster_url)
    if safe_poster:
        embed["thumbnail"] = {"url": safe_poster}

    return {
        "embeds": [embed],
        "allowed_mentions": {"parse": []},
    }


def _payload_fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class DiscordLiveTransport:
    """Rate-limit-safe Discord webhook client supporting create (?wait=true), edit, and delete."""

    def __init__(
        self,
        webhook_url: str = "",
        *,
        timeout: float = 10.0,
        source: str = "media-sync",
        allow_loopback_http: bool = False,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.webhook_url = (webhook_url or "").strip().rstrip("/")
        self.timeout = timeout
        self.source = source
        self.allow_loopback_http = allow_loopback_http
        self._time = time_fn
        self._cooldown_until = 0.0

    def is_valid(self) -> tuple[bool, str]:
        return validate_webhook_url(self.webhook_url, allow_loopback_http=self.allow_loopback_http)

    def _in_cooldown(self) -> bool:
        return self._time() < self._cooldown_until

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
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = int(resp.status)
                raw = resp.read().decode("utf-8", errors="replace")
                if not raw.strip():
                    return status, None, "ok"
                try:
                    return status, json.loads(raw), "ok"
                except json.JSONDecodeError:
                    return status, None, "invalid_json"
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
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
            return status, None, f"http_{status}"
        except Exception as exc:
            return None, None, sanitize_text(type(exc).__name__)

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


def slots_to_card_items(sab_queue: Optional[dict[str, Any]], *, max_active: int = 5) -> list[dict[str, Any]]:
    """Convert SABnzbd queue slots into neutral live-card descriptor dicts."""
    if not isinstance(sab_queue, dict):
        return []
    slots = sab_queue.get("slots") or []
    out: list[dict[str, Any]] = []
    for slot in slots[: max(1, int(max_active))]:
        if not isinstance(slot, dict):
            continue
        name = sanitize_text(slot.get("filename") or "Download")
        nzo_id = str(slot.get("nzo_id") or "").strip()
        key = f"sab:{nzo_id}" if nzo_id else f"title:{normalize_title(name)}"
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
                "title": name,
                "stage": raw_status,
                "progress_pct": pct,
                "size_mb": size_mb,
                "eta": format_eta(slot.get("timeleft")),
                "quality": extract_quality_label(name),
                "poster_url": str(slot.get("poster_url") or ""),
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
        delete_on_complete: bool = False,
        source: str = "media-sync",
    ) -> None:
        self.transport = transport
        self.min_edit_sec = max(1.0, float(min_edit_sec))
        self.max_active = max(1, int(max_active))
        self.delete_on_complete = bool(delete_on_complete)
        self.source = source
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
    ) -> dict[str, Any]:
        """Reconcile active items against tracked live cards (zero HTTP unless apply_actions=True)."""
        summary: dict[str, Any] = {
            "enabled": True,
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
                summary["blocked"] = True
                summary["reason"] = f"invalid_webhook:{reason}"
                return summary

        active_keys: set[str] = set()
        for item in active_items[: self.max_active]:
            if not isinstance(item, dict) or not item.get("key"):
                continue
            key = str(item["key"])
            active_keys.add(key)
            stage = sanitize_text(item.get("stage") or "Downloading")
            payload = build_live_embed_payload(
                title=str(item.get("title") or "Download"),
                stage=stage,
                progress_pct=float(item.get("progress_pct") or 0.0),
                size_mb=float(item.get("size_mb") or 0.0),
                eta=str(item.get("eta") or ""),
                quality=str(item.get("quality") or ""),
                detail=str(item.get("detail") or ""),
                poster_url=str(item.get("poster_url") or ""),
                source=self.source,
            )
            fp = _payload_fingerprint(payload)
            entry = self._cards.get(key)

            if entry is None or not entry.get("message_id"):
                summary["actions"].append({"key": key, "op": "create", "stage": stage})
                if apply_actions:
                    msg_id, status = self.transport.create_message(payload)
                    if msg_id:
                        self._cards[key] = {
                            "message_id": msg_id,
                            "fingerprint": fp,
                            "stage": stage.lower(),
                            "updated_at": now,
                            "title": sanitize_text(item.get("title") or "")[:120],
                        }
                    else:
                        summary["errors"].append(f"create:{key}:{status}")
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
                    entry.update({"fingerprint": fp, "stage": stage.lower(), "updated_at": now})
                elif status == "http_404":
                    entry.pop("message_id", None)
                    summary["errors"].append(f"edit:{key}:http_404_cleared")
                else:
                    summary["errors"].append(f"edit:{key}:{status}")

        # Finalize cards that left the active queue
        for key in list(self._cards):
            if key in active_keys:
                continue
            entry = self._cards[key]
            msg_id = str(entry.get("message_id") or "")
            if self.delete_on_complete:
                summary["actions"].append({"key": key, "op": "delete"})
                if apply_actions and msg_id:
                    ok, status = self.transport.delete_message(msg_id)
                    if ok:
                        self._cards.pop(key, None)
                    else:
                        summary["errors"].append(f"delete:{key}:{status}")
                elif apply_actions:
                    self._cards.pop(key, None)
                continue

            if str(entry.get("stage") or "").lower() == "completed":
                continue
            final_payload = build_live_embed_payload(
                title=str(entry.get("title") or key),
                stage="Completed",
                progress_pct=100.0,
                detail="Left active download queue.",
                source=self.source,
            )
            summary["actions"].append({"key": key, "op": "complete"})
            if apply_actions and msg_id:
                ok, status = self.transport.edit_message(msg_id, final_payload)
                if ok:
                    entry.update(
                        {
                            "fingerprint": _payload_fingerprint(final_payload),
                            "stage": "completed",
                            "updated_at": now,
                        }
                    )
                elif status == "http_404":
                    self._cards.pop(key, None)
                else:
                    summary["errors"].append(f"complete:{key}:{status}")
            elif apply_actions:
                self._cards.pop(key, None)

        summary["tracked_count"] = len(self._cards)
        return summary
