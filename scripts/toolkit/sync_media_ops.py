"""Import health, deduplication, retry circuit-breaker, and consistency checks."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Optional

from .media_server_checks import media_playable
from .media_titles import filename_mentions_episode, matches_title, season_episode_from_text, series_aliases
from .storage import is_dir_empty_safe, path_exists_safe

BLOCKED_MESSAGE_TERMS: tuple[str, ...] = (
    "manual import",
    "title mismatch",
    "unknown series",
    "unknown movie",
)
SAB_PROCESSING_TOKENS: tuple[str, ...] = ("extract", "unpack", "verify", "verif", "repair")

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


def sab_status_map(slots: Optional[list[dict[str, Any]]]) -> dict[str, str]:
    """Map SABnzbd queue slot nzo_id values to lowercased slot statuses."""
    if not isinstance(slots, list):
        return {}
    return {
        str(s["nzo_id"]): str(s.get("status") or "").strip().lower()
        for s in slots
        if isinstance(s, dict) and s.get("nzo_id")
    }


def is_sab_processing_status(status: str) -> bool:
    """Return True when a SABnzbd slot is extracting, unpacking, verifying, or repairing."""
    low = str(status or "").lower()
    return any(tok in low for tok in SAB_PROCESSING_TOKENS)


def is_delayed_queue_record(record: dict[str, Any]) -> bool:
    """Return True for *arr DelayProfile entries not yet handed off to a download client."""
    return str(record.get("status") or "").strip().lower() == "delay" and not record.get("downloadId")


def is_blocked_queue_record(record: dict[str, Any]) -> bool:
    """Return True when a queue record is blocked waiting for manual import intervention."""
    tracked_state = str(record.get("trackedDownloadState") or "").strip().lower()
    tracked_status = str(record.get("trackedDownloadStatus") or "").strip().lower()
    msg_text = status_messages_text(record).lower()
    return (
        "importblocked" in tracked_state
        or ("importpending" in tracked_state and "warning" in tracked_status)
        or any(term in msg_text for term in BLOCKED_MESSAGE_TERMS)
    )


def is_orphaned_queue_record(
    record: dict[str, Any],
    *,
    mount_ok: bool = True,
    downloads_dir: str = "",
) -> bool:
    """Return True for stale *arr queue items whose files are already gone/empty.

    Filesystem-absence checks are strictly suppressed when ``mount_ok`` is False,
    for healthy ``importPending`` records without missing-file messages, and for
    paths outside ``downloads_dir`` (when supplied) so path-mapping mismatches
    never falsely remove active queue entries.
    """
    if not mount_ok:
        return False
    msg_text = status_messages_text(record).lower()
    output_path = str(record.get("outputPath") or "").strip()
    tracked_status = str(record.get("trackedDownloadStatus") or "").strip().lower()
    tracked_state = str(record.get("trackedDownloadState") or "").strip().lower()
    says_missing = "no files found" in msg_text or "not eligible" in msg_text

    if downloads_dir and output_path:
        try:
            base_norm = os.path.normpath(os.path.realpath(downloads_dir))
            out_norm = os.path.normpath(os.path.realpath(output_path))
            if out_norm != base_norm and not out_norm.startswith(base_norm + os.sep):
                return False
        except OSError:
            return False

    missing_or_empty = not output_path or not path_exists_safe(output_path) or is_dir_empty_safe(output_path)
    if says_missing and missing_or_empty:
        return True
    if output_path and not path_exists_safe(output_path) and not (tracked_status == "ok" and tracked_state == "importpending"):
        return True
    return False


class ImportClaimTracker:
    """Thread-safe hierarchical TTL lock preventing duplicate or racing import processing."""

    def __init__(self, *, ttl_sec: float = 180.0) -> None:
        self.ttl_sec = max(1.0, float(ttl_sec))
        self._lock = threading.Lock()
        self._claims: dict[str, float] = {}

    def _prune_locked(self, now_mono: float) -> None:
        for path in list(self._claims):
            if (now_mono - self._claims[path]) > self.ttl_sec:
                self._claims.pop(path, None)

    @staticmethod
    def _overlaps(norm: str, claimed: str) -> bool:
        return norm == claimed or norm.startswith(claimed + os.sep) or claimed.startswith(norm + os.sep)

    def claim(self, path: str, *, now: float | None = None) -> bool:
        if not path:
            return False
        norm = os.path.normpath(path)
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._prune_locked(ts)
            if any(self._overlaps(norm, existing) for existing in self._claims):
                return False
            self._claims[norm] = ts
            return True

    def is_claimed(self, path: str, *, now: float | None = None) -> bool:
        if not path:
            return False
        norm = os.path.normpath(path)
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._prune_locked(ts)
            return any(self._overlaps(norm, existing) for existing in self._claims)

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


def queue_tracker_key(record: dict[str, Any], *, service: str = "") -> str:
    """Return a service-scoped tracker key so Radarr and Sonarr queue IDs never collide."""
    raw = str(record.get("id") or record.get("downloadId") or record.get("title") or "")
    return f"{service}:{raw}" if service else raw


def classify_queue_record(
    record: dict[str, Any],
    *,
    first_seen: dict[str, float],
    now: float,
    fatal_grace_sec: float = 60.0,
    stuck_deadman_sec: float = 900.0,
    service: str = "",
    sab_status: Optional[dict[str, str]] = None,
) -> str:
    """Classify a download/import queue entry without mutating remote services."""
    key = queue_tracker_key(record, service=service)
    status = str(record.get("status", "")).strip().lower()
    tracked_state = str(record.get("trackedDownloadState", "")).strip().lower()
    tracked_status = str(record.get("trackedDownloadStatus", "")).strip().lower()
    msg_text = status_messages_text(record)
    msg_low = msg_text.lower()
    nzo_id = str(record.get("downloadId") or "")
    slot_status = (sab_status.get(nzo_id, "") if (sab_status is not None and nzo_id) else "")

    if is_delayed_queue_record(record):
        first_seen.pop(key, None)
        return "delayed"

    # Never mark an active SAB download or unpack/verify/repair slot as stuck.
    if slot_status == "failed":
        started = first_seen.setdefault(key, now)
        age = max(0.0, now - started)
        return "fatal_reject" if age >= fatal_grace_sec else "retry_wait"

    sab_in_flight = bool(sab_status is not None and nzo_id and nzo_id in sab_status)
    if (
        sab_in_flight
        or is_sab_processing_status(slot_status)
        or status in ("downloading", "queued")
        or (tracked_state in ("downloading", "queued") and tracked_status not in ("warning", "error"))
    ):
        first_seen.pop(key, None)
        return "ok"

    is_problem = (
        tracked_status in ("warning", "error")
        or status in ("warning", "error")
        or tracked_state in ("importblocked", "importpending", "failed")
        or "manual import" in msg_low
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
    """Match an orphaned filename against known library metadata and aliases (title + SxxEyy safe)."""
    se = season_episode_from_text(filename) if media_type == "tv" else None
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        aliases = series_aliases(cand)
        if not aliases:
            continue
        if not any(matches_title(alias, filename) for alias in aliases):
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
