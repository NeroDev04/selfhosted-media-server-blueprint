"""Import health, deduplication, retry circuit-breaker, and consistency checks."""

from __future__ import annotations

import math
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
    "sample file",
    "is a sample",
    "appears to be a sample",
    "sample detected",
    "matched sample",
    "corrupt",
    "corrupted",
    "invalid video",
    "unable to determine",
    "no video",
    "encrypted",
    "password protected",
    "password-protected",
    "password required",
    "password is required",
    "requires a password",
    "requires password",
    "needs password",
    "wrong password",
    "incorrect password",
    "bad password",
    "repair failed",
    "not enough repair blocks",
    "unpack failed",
    "not a valid",
    "ffmpeg error",
    "ffmpeg failed",
    "ffmpeg exited",
    "ffprobe error",
    "ffprobe failed",
    "ffprobe exited",
    "unable to parse media info",
    "unable to parse mediainfo",
    "could not read mediainfo",
    "mediainfo error",
    "mediainfo failed",
    "failed to read mediainfo",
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
    if any(seg.strip().rstrip(".!:") == "sample" for seg in low.split("|")):
        return True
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

    def ensure_first_seen(self, key: str, *, now: float | None = None) -> float:
        ts = time.time() if now is None else float(now)
        entry = self._state.setdefault(
            key,
            {"first_seen": ts, "retries": 0, "last_attempt": 0.0, "lockout_alert_sent": False},
        )
        if not isinstance(entry.get("first_seen"), (int, float)) or isinstance(entry.get("first_seen"), bool):
            entry["first_seen"] = ts
        return float(entry["first_seen"])

    def should_attempt(
        self,
        key: str,
        *,
        now: float | None = None,
        cooldown_sec: float | None = None,
        lockout_sec: float | None = None,
    ) -> tuple[bool, str]:
        ts = time.time() if now is None else now
        entry = self._state.get(key)
        if not entry:
            return True, "initial"
        retries = int(entry.get("retries", 0))
        last = float(entry.get("last_attempt", 0.0))
        if retries == 0 and last == 0.0:
            return True, "initial"
        if retries >= self.max_retries:
            eff_lockout = self.lockout_sec if lockout_sec is None else max(0.0, float(lockout_sec))
            eff_long = max(eff_lockout, self.long_lockout_sec)
            window = eff_long if (entry.get("lockout_alert_sent") or entry.get("retry_notification")) else eff_lockout
            if (ts - last) < window:
                return False, "locked_out"
            return True, "lockout_reprobe"
        eff_cooldown = self.cooldown_sec if cooldown_sec is None else max(0.0, float(cooldown_sec))
        if (ts - last) < eff_cooldown:
            return False, "cooldown"
        return True, "retry"

    def can_emit_lockout_alert(self, key: str, *, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        entry = self._state.get(key)
        if not entry or entry.get("lockout_alert_sent"):
            return False
        retry_at = entry.get("alert_retry_at")
        if isinstance(retry_at, (int, float)) and not isinstance(retry_at, bool) and ts < float(retry_at):
            return False
        return True

    def record_failure(self, key: str, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        entry = self._state.setdefault(key, {"retries": 0, "last_attempt": 0.0, "lockout_alert_sent": False})
        entry["retries"] = int(entry.get("retries", 0)) + 1
        entry["last_attempt"] = ts
        return dict(entry)

    def mark_lockout_alert_sent(self, key: str) -> None:
        if key in self._state:
            self._state[key]["lockout_alert_sent"] = True
            self._state[key]["retry_notification"] = False
            self._state[key].pop("alert_retry_at", None)

    def mark_lockout_alert_pending(
        self,
        key: str,
        *,
        now: float | None = None,
        retry_cooldown_sec: float = 60.0,
    ) -> None:
        if key not in self._state:
            return
        ts = time.time() if now is None else float(now)
        self._state[key]["lockout_alert_sent"] = False
        self._state[key]["retry_notification"] = True
        if retry_cooldown_sec > 0.0:
            self._state[key]["alert_retry_at"] = ts + float(retry_cooldown_sec)
        else:
            self._state[key].pop("alert_retry_at", None)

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
        entry = self._state.setdefault(item_key, {"first_seen": ts, "count": 0, "last_seen": ts})
        entry["count"] = int(entry.get("count", 0)) + 1
        entry["last_seen"] = ts
        elapsed = ts - float(entry["first_seen"])
        if entry["count"] >= self.min_cycles and elapsed >= self.min_sec:
            return "propose_remove"
        return "debouncing"

    def prune(self, max_age_sec: float, *, now: float | None = None) -> int:
        """Remove stale entries not observed within ``max_age_sec`` (backwards-compatible)."""
        raw_now = time.time() if now is None else now
        if isinstance(raw_now, bool) or isinstance(max_age_sec, bool):
            return 0
        try:
            ts = float(raw_now)
            age = float(max_age_sec)
        except (TypeError, ValueError, OverflowError):
            return 0
        if not math.isfinite(ts) or not math.isfinite(age):
            return 0
        cutoff = ts - max(0.0, age)
        if not math.isfinite(cutoff):
            return 0
        stale: list[str] = []
        for k, entry in self._state.items():
            if not isinstance(entry, dict):
                continue
            raw_ts = entry.get("last_seen") if entry.get("last_seen") is not None else entry.get("first_seen")
            if raw_ts is None or isinstance(raw_ts, bool):
                continue
            try:
                entry_ts = float(raw_ts)
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(entry_ts):
                continue
            # Preserve future timestamps (e.g. backward NTP clock jump) rather than wrongly pruning them.
            if entry_ts < cutoff:
                stale.append(k)
        for k in stale:
            self._state.pop(k, None)
        return len(stale)


SEERR_REQUEST_PENDING = 1
SEERR_REQUEST_APPROVED = 2
SEERR_REQUEST_DECLINED = 3
SEERR_REQUEST_FAILED = 4
SEERR_REQUEST_COMPLETED = 5

SEERR_MEDIA_AVAILABLE = 5
SEERR_MEDIA_PARTIALLY_AVAILABLE = 4


def parse_seerr_season_int(val: Any) -> Optional[int]:
    """Parse a non-negative season number, rejecting None, bool, negative, and invalid values."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, str):
        text = val.strip()
        if text.isdigit():
            return int(text)
    return None


def parse_positive_id_str(val: Any) -> str:
    """Return canonical positive integer ID string, or empty string for absent/invalid/bool/zero."""
    if val is None or isinstance(val, bool):
        return ""
    if isinstance(val, int):
        return str(val) if val > 0 else ""
    if isinstance(val, str):
        text = val.strip()
        if text.isdigit() and int(text) > 0:
            return str(int(text))
    return ""


def _inspect_optional_positive_id(val: Any) -> tuple[bool, str]:
    """Return (valid, normalized_id): absent -> (True, ''), positive int -> (True, id), malformed -> (False, '')."""
    if val is None:
        return True, ""
    if isinstance(val, str) and not val.strip():
        return True, ""
    norm = parse_positive_id_str(val)
    return (True, norm) if norm else (False, "")


def parse_seerr_status_int(val: Any) -> Optional[int]:
    """Parse a Seerr integer status code strictly (rejects bool, float, empty, invalid)."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        text = val.strip()
        if text.isdigit():
            return int(text)
    return None


def extract_seerr_request_seasons(req: dict[str, Any]) -> Optional[set[int]]:
    """Return validated requested season numbers (empty set if omitted/empty), or None if malformed."""
    raw = req.get("seasons")
    if raw is None:
        return set()
    if not isinstance(raw, list):
        return None
    out: set[int] = set()
    for sn in raw:
        if not isinstance(sn, dict):
            return None
        snum = parse_seerr_season_int(sn.get("seasonNumber"))
        if snum is None:
            return None
        out.add(snum)
    return out


def match_seerr_request_identity(
    req: dict[str, Any],
    *,
    expected_type: str,
    target_tmdb: Any = None,
    target_tvdb: Any = None,
) -> str:
    """Strictly match a Seerr request against a movie/TV target.

    Returns one of: 'match', 'conflict', 'no_match', 'invalid'.
    - Never matches across media types ('movie' vs 'tv').
    - Returns 'conflict' when one stable ID matches while the other present ID contradicts.
    - Returns 'invalid' when type/media/IDs are malformed (never treated as safe match/skip).
    - Allows a unique match when an optional ID is genuinely absent on one side.
    """
    if expected_type not in ("movie", "tv") or not isinstance(req, dict):
        return "invalid"
    req_type = str(req.get("type") or "").strip().lower()
    if req_type not in ("movie", "tv"):
        return "invalid"
    rm = req.get("media")
    if not isinstance(rm, dict):
        return "invalid"
    if req_type != expected_type:
        return "no_match"

    t_tmdb_ok, t_tmdb = _inspect_optional_positive_id(target_tmdb)
    r_tmdb_ok, r_tmdb = _inspect_optional_positive_id(rm.get("tmdbId"))
    if not t_tmdb_ok or not r_tmdb_ok:
        return "invalid"

    def _validate_matched_ids() -> str:
        # Never confuse a valid media.id with a missing/invalid request id (e.g. bool/0/negative/text).
        if not parse_positive_id_str(req.get("id")):
            return "invalid"
        rm_id_ok, _rm_id = _inspect_optional_positive_id(rm.get("id"))
        if not rm_id_ok:
            return "invalid"
        return "match"

    if expected_type == "movie":
        if t_tmdb and r_tmdb:
            return _validate_matched_ids() if t_tmdb == r_tmdb else "no_match"
        return "no_match"

    t_tvdb_ok, t_tvdb = _inspect_optional_positive_id(target_tvdb)
    r_tvdb_ok, r_tvdb = _inspect_optional_positive_id(rm.get("tvdbId"))
    if not t_tvdb_ok or not r_tvdb_ok:
        return "invalid"

    tmdb_eq = bool(t_tmdb and r_tmdb and t_tmdb == r_tmdb)
    tvdb_eq = bool(t_tvdb and r_tvdb and t_tvdb == r_tvdb)
    tmdb_diff = bool(t_tmdb and r_tmdb and t_tmdb != r_tmdb)
    tvdb_diff = bool(t_tvdb and r_tvdb and t_tvdb != r_tvdb)
    if (tmdb_eq and tvdb_diff) or (tvdb_eq and tmdb_diff):
        return "conflict"
    if tmdb_diff or tvdb_diff:
        return "no_match"
    if tmdb_eq or tvdb_eq:
        return _validate_matched_ids()
    return "no_match"


def seerr_request_is_active_protection(req: dict[str, Any], *, target_season: Optional[int] = None) -> bool:
    """Return True if a matched Seerr request represents an active, unfulfilled, or unclear request.

    Seerr semantics:
      - request.status: 1=PENDING, 2=APPROVED, 3=DECLINED, 4=FAILED, 5=COMPLETED.
      - media.status:   1=UNKNOWN, 2=PENDING, 3=PROCESSING, 4=PARTIALLY_AVAILABLE, 5=AVAILABLE.
      - Approved (2) requests remain status=2 in Seerr even after fulfillment; only media.status==5
        (or for TV with media.status==4, explicit media.seasons entry status==5 for target_season)
        marks the request fulfilled so legitimate retention is not blocked permanently.
      - Missing/unknown request or media status protects conservatively (fail-closed).
    """
    if not isinstance(req, dict):
        return True
    req_status = parse_seerr_status_int(req.get("status"))
    if req_status == SEERR_REQUEST_DECLINED or req_status == SEERR_REQUEST_COMPLETED:
        return False
    if req_status is None or req_status not in (
        SEERR_REQUEST_PENDING,
        SEERR_REQUEST_APPROVED,
        SEERR_REQUEST_FAILED,
    ):
        return True

    req_type = str(req.get("type") or "").strip().lower()
    if req_type == "tv" and target_season is not None:
        req_seasons = extract_seerr_request_seasons(req)
        if req_seasons is None:
            return True
        # When request explicitly scopes seasons, do not block unrelated seasons.
        if req_seasons and target_season not in req_seasons:
            return False

    if req_status in (SEERR_REQUEST_PENDING, SEERR_REQUEST_FAILED):
        return True

    # APPROVED (2): fulfilled only when media (or matching TV season when partially available) is AVAILABLE (5).
    media = req.get("media")
    if not isinstance(media, dict):
        return True
    media_status = parse_seerr_status_int(media.get("status"))
    if media_status == SEERR_MEDIA_AVAILABLE:
        return False
    if req_type == "tv" and target_season is not None and media_status == SEERR_MEDIA_PARTIALLY_AVAILABLE:
        m_seasons = media.get("seasons")
        if isinstance(m_seasons, list):
            for msn in m_seasons:
                if not isinstance(msn, dict):
                    return True
                snum = parse_seerr_season_int(msn.get("seasonNumber"))
                if snum is None:
                    return True
                if snum == target_season:
                    return parse_seerr_status_int(msn.get("status")) != SEERR_MEDIA_AVAILABLE
    return True
