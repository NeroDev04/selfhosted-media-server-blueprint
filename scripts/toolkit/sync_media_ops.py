"""Import health, deduplication, retry circuit-breaker, and consistency checks."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Optional

from .media_server_checks import media_playable
from .media_titles import filename_mentions_episode, matches_title, season_episode_from_text

FATAL_IMPORT_TERMS: tuple[str, ...] = (
    "sample",
    "sample file",
    "corrupt",
    "corrupted",
    "invalid video",
    "unable to determine",
    "no video",
    "encrypted",
    "password protected",
    "password",
    "repair failed",
    "not enough repair blocks",
    "unpack failed",
    "not a valid",
    "ffmpeg",
    "mediainfo",
)


def path_keys(raw_path: Optional[str]) -> set[str]:
    if not raw_path:
        return set()
    norm = os.path.normpath(str(raw_path)).rstrip("/").lower()
    return {f"path:{norm}"} if norm else set()


def identity_keys(item: Optional[dict[str, Any]]) -> set[str]:
    """Extract provider-ID and normalized-path keys to prevent remake/alias collisions."""
    keys: set[str] = set()
    if not isinstance(item, dict):
        return keys
    provider_ids = item.get("ProviderIds") if isinstance(item.get("ProviderIds"), dict) else {}
    for key, arr_field, jf_field in (
        ("tmdb", "tmdbId", "Tmdb"),
        ("tvdb", "tvdbId", "Tvdb"),
        ("imdb", "imdbId", "Imdb"),
    ):
        val = item.get(arr_field) or provider_ids.get(jf_field) or provider_ids.get(key)
        if val:
            clean = str(val).strip().lower()
            if clean:
                keys.add(f"provider:{key}:{clean}")
    for p_field in ("path", "Path"):
        if item.get(p_field):
            keys.update(path_keys(str(item[p_field])))
    return keys


def has_protected_tag(tags: Any, protected_tags: frozenset[str]) -> bool:
    """Return True if any tag label matches a configured protection tag."""
    if not tags:
        return False
    protected_lower = {t.strip().lower() for t in protected_tags}
    for tag in tags:
        clean = str(tag or "").strip().lower()
        if clean in protected_lower:
            return True
    return False


def status_messages_text(record: dict[str, Any]) -> str:
    parts: list[str] = []
    if record.get("errorMessage"):
        parts.append(str(record["errorMessage"]))
    for entry in record.get("statusMessages") or []:
        if isinstance(entry, dict):
            if entry.get("title"):
                parts.append(str(entry["title"]))
            for msg in entry.get("messages") or []:
                parts.append(str(msg))
    return " | ".join(parts)


def has_fatal_import_rejection(text: str) -> bool:
    low = (text or "").lower()
    return any(term in low for term in FATAL_IMPORT_TERMS)


class ImportClaimTracker:
    """Thread-safe TTL lock preventing duplicate import processing of the same path."""

    def __init__(self, *, ttl_sec: float = 180.0) -> None:
        self.ttl_sec = max(1.0, float(ttl_sec))
        self._lock = threading.Lock()
        self._claims: dict[str, float] = {}

    def _prune_locked(self, now_mono: float) -> None:
        for path in list(self._claims):
            if (now_mono - self._claims[path]) > self.ttl_sec:
                self._claims.pop(path, None)

    def claim(self, path: str, *, now: float | None = None) -> bool:
        if not path:
            return False
        norm = os.path.normpath(path)
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._prune_locked(ts)
            if norm in self._claims:
                return False
            self._claims[norm] = ts
            return True

    def release(self, path: str) -> None:
        if not path:
            return
        norm = os.path.normpath(path)
        with self._lock:
            self._claims.pop(norm, None)


class RetryCircuitBreaker:
    """Per-key retry budget with cooldown and short/long lockout."""

    def __init__(
        self,
        *,
        max_retries: int = 3,
        cooldown_sec: float = 600.0,
        lockout_sec: float = 6 * 3600.0,
        long_lockout_sec: float = 24 * 3600.0,
    ) -> None:
        self.max_retries = max(1, int(max_retries))
        self.cooldown_sec = max(0.0, float(cooldown_sec))
        self.lockout_sec = max(0.0, float(lockout_sec))
        self.long_lockout_sec = max(self.lockout_sec, float(long_lockout_sec))
        self._state: dict[str, dict[str, Any]] = {}

    def load(self, data: dict[str, Any] | None) -> None:
        if isinstance(data, dict):
            self._state = {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}

    def export(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self._state.items()}

    def should_attempt(self, key: str, *, now: float | None = None) -> tuple[bool, str]:
        ts = time.time() if now is None else now
        entry = self._state.get(key)
        if not entry:
            return True, "initial"
        retries = int(entry.get("retries", 0))
        last = float(entry.get("last_attempt", 0.0))
        if retries >= self.max_retries:
            window = self.long_lockout_sec if entry.get("lockout_alert_sent") else self.lockout_sec
            if (ts - last) < window:
                return False, "locked_out"
            return True, "lockout_reprobe"
        if (ts - last) < self.cooldown_sec:
            return False, "cooldown"
        return True, "retry"

    def record_failure(self, key: str, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        entry = self._state.setdefault(key, {"retries": 0, "last_attempt": 0.0, "lockout_alert_sent": False})
        entry["retries"] = int(entry.get("retries", 0)) + 1
        entry["last_attempt"] = ts
        return dict(entry)

    def mark_lockout_alert_sent(self, key: str) -> None:
        if key in self._state:
            self._state[key]["lockout_alert_sent"] = True

    def record_success(self, key: str) -> None:
        self._state.pop(key, None)


def classify_queue_record(
    record: dict[str, Any],
    *,
    first_seen: dict[str, float],
    now: float,
    fatal_grace_sec: float = 60.0,
    stuck_deadman_sec: float = 900.0,
) -> str:
    """Classify a download/import queue entry without mutating remote services."""
    key = str(record.get("id") or record.get("downloadId") or record.get("title") or "")
    status = str(record.get("status", "")).strip().lower()
    tracked_state = str(record.get("trackedDownloadState", "")).strip().lower()
    tracked_status = str(record.get("trackedDownloadStatus", "")).strip().lower()
    msg_text = status_messages_text(record)

    if status == "delay":
        return "delayed"
    if tracked_state in ("downloading", "queued") and tracked_status not in ("warning", "error"):
        first_seen.pop(key, None)
        return "ok"

    is_problem = (
        tracked_status in ("warning", "error")
        or tracked_state in ("importblocked", "importpending", "failed")
        or has_fatal_import_rejection(msg_text)
    )
    if not is_problem:
        first_seen.pop(key, None)
        return "ok"

    started = first_seen.setdefault(key, now)
    age = max(0.0, now - started)
    if has_fatal_import_rejection(msg_text):
        return "fatal_reject" if age >= fatal_grace_sec else "retry_wait"
    if age >= stuck_deadman_sec:
        return "stuck_deadman"
    return "retry_wait"


def is_settled(mtime_epoch: float, now_epoch: float, settle_sec: float) -> bool:
    return (now_epoch - mtime_epoch) >= max(0.0, settle_sec)


def match_orphan_candidate(
    filename: str,
    candidates: list[dict[str, Any]],
    *,
    media_type: str = "tv",
) -> Optional[dict[str, Any]]:
    """Match an orphaned filename against known library metadata (title + SxxEyy safe)."""
    se = season_episode_from_text(filename) if media_type == "tv" else None
    for cand in candidates:
        title = str(cand.get("title") or "")
        if not matches_title(title, filename):
            continue
        if media_type == "tv" and se is not None:
            if not filename_mentions_episode(filename, se[0], se[1]):
                continue
        return cand
    return None


def check_library_consistency(
    jellyfin_items: list[dict[str, Any]],
    *,
    fs_exists_fn: Callable[[str], bool] = os.path.exists,
) -> dict[str, Any]:
    """Read-only metadata & file consistency report (virtual/missing/unplayable/duplicates)."""
    missing_files: list[str] = []
    unplayable: list[str] = []
    virtual_items: list[str] = []
    by_provider: dict[str, list[str]] = {}

    for item in jellyfin_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("Id") or "unknown")
        loc_type = str(item.get("LocationType") or "").lower()
        if loc_type == "virtual":
            virtual_items.append(name)
            continue
        item_path = str(item.get("Path") or "")
        if item_path and not fs_exists_fn(item_path):
            missing_files.append(f"{name}: {item_path}")
        if item.get("Type") in ("Movie", "Episode") and not media_playable(item):
            unplayable.append(name)
        for key in identity_keys(item):
            if key.startswith("provider:"):
                by_provider.setdefault(key, []).append(name)

    duplicates = {k: v for k, v in sorted(by_provider.items()) if len(v) > 1}
    return {
        "scanned": len(jellyfin_items),
        "virtual_items": virtual_items,
        "missing_files": missing_files,
        "unplayable_items": unplayable,
        "duplicate_provider_keys": duplicates,
    }


def evaluate_failed_requests(
    requests: list[dict[str, Any]],
    *,
    breaker: RetryCircuitBreaker,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Return read-only retry proposals for failed requests respecting circuit-breaker state."""
    ts = time.time() if now is None else now
    proposals: list[dict[str, Any]] = []
    for req in requests:
        if not isinstance(req, dict):
            continue
        # Seerr/Jellyseerr convention: status 4 = FAILED
        if int(req.get("status", 0)) != 4:
            continue
        req_id = str(req.get("id", "unknown"))
        key = f"request:{req_id}"
        allowed, reason = breaker.should_attempt(key, now=ts)
        proposals.append({"request_id": req_id, "retry_allowed": allowed, "reason": reason})
    return proposals


class MissingItemTracker:
    """Debounce tracker emitting deletion-sync proposals only after sustained absence."""

    def __init__(self, *, min_cycles: int = 5, min_sec: float = 300.0) -> None:
        self.min_cycles = max(1, int(min_cycles))
        self.min_sec = max(0.0, float(min_sec))
        self._state: dict[str, dict[str, Any]] = {}

    def load(self, data: dict[str, Any] | None) -> None:
        if isinstance(data, dict):
            self._state = {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}

    def export(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self._state.items()}

    def observe(self, item_key: str, *, present: bool, now: float | None = None) -> str:
        """Return 'present', 'debouncing', or 'propose_remove' (never deletes anything)."""
        ts = time.time() if now is None else now
        if present:
            self._state.pop(item_key, None)
            return "present"
        entry = self._state.setdefault(item_key, {"first_seen": ts, "count": 0})
        entry["count"] = int(entry.get("count", 0)) + 1
        elapsed = ts - float(entry["first_seen"])
        if entry["count"] >= self.min_cycles and elapsed >= self.min_sec:
            return "propose_remove"
        return "debouncing"
