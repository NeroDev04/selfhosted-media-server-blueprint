"""Optional, independently gated automation task modules for media-sync.

Every task obeys strict fail-closed safety invariants:
  - Disabled by default (`MEDIA_SYNC_ENABLE_<TASK>=false`).
  - Proposal-only unless ALL THREE gates hold:
      1. task flag enabled (`MEDIA_SYNC_ENABLE_<TASK>=true`),
      2. `MEDIA_SYNC_DRY_RUN=false`,
      3. `--apply` CLI flag passed (`apply_mode=True`).
  - Filesystem/deletion tasks additionally require `mount_ok=True` (canary guard)
    and never follow symlinks or leave their configured root directory.
  - Deletion sync additionally requires `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true`
    and never targets favorites or protected-tag items.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
from typing import Any, Callable, Optional

from .http_client import sanitize_text
from .media_check import FAR_FUTURE, is_junk_path, parse_iso_date, validate_video_file
from .media_titles import (
    extract_canonical_title,
    extract_title_number_tokens,
    is_multi_episode_text,
    matches_title,
    normalize_title,
    season_episode_from_text,
    series_aliases,
)
from .storage import VIDEO_EXTENSIONS, folder_has_videos, is_dir_empty_safe, latest_mtime, path_exists_safe
from .sync_auto_retention import (
    MAINTAINERR_DELETING_ACTIONS,
    expand_stream_keys,
    maintainerr_item_keys,
    movie_initial_import_dt,
    season_identity_keys,
    season_initial_import_dt,
)
from .sync_config import SyncSettings
from .sync_media_ops import (
    ImportClaimTracker,
    MissingItemTracker,
    RetryCircuitBreaker,
    classify_queue_record,
    extract_seerr_request_seasons,
    has_fatal_import_rejection,
    identity_keys,
    is_blocked_queue_record,
    is_delayed_queue_record,
    is_orphaned_queue_record,
    is_sab_processing_status,
    match_orphan_candidate,
    match_seerr_request_identity,
    parse_positive_id_str,
    queue_tracker_key,
    sab_status_map,
)
from .sync_queue import compute_tuning_diff

MAX_RECOVERY_RECORDS = 100
INTEGRITY_BLOCKED_MARKER = ".media_integrity_blocked"
RE_NUMERIC_DUP_SUFFIX = re.compile(r"\.\d{1,3}$")
RE_OBFUSCATED_NAME = re.compile(r"^[a-zA-Z0-9]{16,}$")
RE_YEAR_TOKEN = re.compile(r"\b(19\d\d|20\d\d)\b")
TEMP_CLEANUP_PREFIXES = ("_FAILED_", "_UNPACK_")
CLEANUP_CATEGORIES = ("movies", "tv")
TITLE_STOPWORDS = frozenset({"the", "der", "die", "das", "ein", "eine", "and", "und", "of", "for", "with"})
MANUAL_IMPORT_TIMEOUT_SEC = 60.0
RECENT_IMPORT_COOLDOWN_SEC = 180.0


LANG_ENGLISH: list[dict[str, Any]] = [{"id": 1, "name": "English"}]
LANG_GERMAN_ENGLISH: list[dict[str, Any]] = [{"id": 4, "name": "German"}, {"id": 1, "name": "English"}]
RE_GERMAN_OR_DL = re.compile(
    r"(?:^|[._\-\s\[])(?:german|deutsch|(?<!web[._\-\s])dl)(?:$|[._\-\s\]])",
    re.IGNORECASE,
)


def _is_integrity_blocked(path: str, *, stop_at: Optional[Path] = None) -> bool:
    """Return True when path or an ancestor (up to ``stop_at``) carries the integrity block marker."""
    if not path:
        return False
    try:
        cur = Path(path)
        if not cur.is_dir():
            cur = cur.parent
        stop_resolved = stop_at.resolve() if stop_at is not None else None
        for _ in range(12):
            cur_resolved = cur.resolve() if stop_resolved is not None else None
            if stop_resolved is not None and cur_resolved == stop_resolved:
                break
            if os.path.exists(os.path.join(str(cur), INTEGRITY_BLOCKED_MARKER)):
                return True
            parent = cur.parent
            if parent == cur:
                break
            if stop_resolved is not None and parent.resolve() == stop_resolved:
                break
            cur = parent
    except OSError:
        return True
    return False


def _rejection_text(rejections: Any) -> str:
    if not rejections:
        return ""
    if isinstance(rejections, str):
        return rejections
    parts: list[str] = []
    if isinstance(rejections, (list, tuple)):
        for entry in rejections:
            if isinstance(entry, str):
                parts.append(entry)
            elif isinstance(entry, dict):
                for fld in ("reason", "message", "title"):
                    if entry.get(fld):
                        parts.append(str(entry[fld]))
    return " | ".join(parts)


_RE_QUALITY_RES_TOKEN = re.compile(r"(?<![a-z0-9])(1080p|2160p|4k|uhd)(?![a-z0-9])", re.IGNORECASE)


def _detect_single_resolution(segment: str) -> Optional[str]:
    """Return '1080p', '2160p', 'ambiguous', or None for a single path segment."""
    if not segment:
        return None
    found: set[str] = set()
    for match in _RE_QUALITY_RES_TOKEN.finditer(segment):
        tok = match.group(1).lower()
        found.add("1080p" if tok == "1080p" else "2160p")
    if not found:
        return None
    if len(found) > 1:
        return "ambiguous"
    return next(iter(found))


def _default_quality_for_hint(hint: str) -> dict[str, Any]:
    """Infer fallback *arr quality from filename first, falling back to parent path only when absent."""
    norm = str(hint or "").replace("\\", "/")
    if "/" in norm:
        parent, filename = norm.rsplit("/", 1)
    else:
        parent, filename = "", norm
    res = _detect_single_resolution(filename)
    if res is None:
        res = _detect_single_resolution(parent)
    if res == "1080p":
        return {
            "quality": {"id": 7, "name": "Bluray-1080p", "source": "bluray", "resolution": 1080},
            "revision": {"version": 1, "real": 0, "isRepack": False},
        }
    if res == "2160p":
        return {
            "quality": {"id": 18, "name": "WEBDL-2160p", "source": "web", "resolution": 2160},
            "revision": {"version": 1, "real": 0, "isRepack": False},
        }
    return {}


def _infer_fallback_languages(hint: str) -> list[dict[str, Any]]:
    if hint and RE_GERMAN_OR_DL.search(hint):
        return list(LANG_GERMAN_ENGLISH)
    return list(LANG_ENGLISH)


def _build_import_file_metadata(
    cand: dict[str, Any],
    *,
    hint: str,
    folder_name: str,
    download_id: Any = None,
) -> dict[str, Any]:
    picked_path = str(cand["path"])
    quality = cand.get("quality")
    languages = cand.get("languages")
    payload: dict[str, Any] = {
        "path": picked_path,
        "folderName": str(cand.get("folderName") or folder_name),
        "quality": quality if (isinstance(quality, dict) and quality) else _default_quality_for_hint(hint),
        "languages": languages if (isinstance(languages, list) and languages) else _infer_fallback_languages(hint),
        "indexerFlags": cand.get("indexerFlags", 0),
        "importMode": "auto",
    }
    if cand.get("releaseGroup"):
        payload["releaseGroup"] = str(cand["releaseGroup"])
    dl_id = download_id or cand.get("downloadId")
    if dl_id:
        payload["downloadId"] = dl_id
    return payload


def _safe_int_id(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _orphan_scan_entries(base_resolved: Path, app_name: str, base_dev: int) -> list[Path]:
    """Return direct release folders under the app's category subdir and flat root without duplicates."""
    target_cat = "movies" if app_name == "radarr" else "tv"
    other_cats = set(CLEANUP_CATEGORIES)
    entries: list[Path] = []
    seen: set[str] = set()

    def _add_if_valid(candidate: Path) -> None:
        if candidate.name.startswith(".") or candidate.name.startswith(TEMP_CLEANUP_PREFIXES):
            return
        if candidate.is_symlink() or not candidate.is_dir():
            return
        if not _path_within_dir(candidate, base_resolved):
            return
        try:
            st = candidate.stat(follow_symlinks=False)
            if st.st_dev != base_dev:
                return
            key = str(candidate.resolve())
        except OSError:
            return
        if key not in seen:
            seen.add(key)
            entries.append(candidate)

    cat_dir = base_resolved / target_cat
    if cat_dir.is_dir() and not cat_dir.is_symlink() and _path_within_dir(cat_dir, base_resolved):
        try:
            if cat_dir.stat(follow_symlinks=False).st_dev == base_dev:
                for sub in sorted(cat_dir.iterdir()):
                    _add_if_valid(sub)
        except OSError:
            pass

    for entry in sorted(base_resolved.iterdir()):
        if entry.name.lower() in other_cats:
            continue
        _add_if_valid(entry)
    return entries


def _safe_str(val: Any) -> str:
    return sanitize_text(str(val or "")).strip()


def run_auto_import_task(
    *,
    app_name: str,
    client: Any,
    queue_records: Optional[list[dict[str, Any]]],
    mount_ok: bool,
    apply_actions: bool,
    sab_queue: Optional[dict[str, Any]] = None,
    require_sab_queue: bool = False,
) -> dict[str, Any]:
    """Propose or trigger import scans for completed queue items waiting to import."""
    result: dict[str, Any] = {"enabled": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "blocked": False}
    if not mount_ok:
        result["blocked"] = True
        result["reason"] = "mount_guard failed"
        return result
    if queue_records is None:
        result["blocked"] = True
        result["reason"] = f"{app_name} queue unavailable"
        return result
    if require_sab_queue and sab_queue is None:
        result["blocked"] = True
        result["reason"] = "sabnzbd queue unavailable"
        return result

    cmd_name = "DownloadedMoviesScan" if app_name == "radarr" else "DownloadedEpisodesScan"
    for rec in queue_records:
        if not isinstance(rec, dict):
            continue
        status = str(rec.get("trackedDownloadStatus") or "").lower()
        state = str(rec.get("trackedDownloadState") or "").lower()
        output_path = str(rec.get("outputPath") or "").strip()
        if status == "ok" and state in ("importpending", "importblocked") and output_path:
            if _is_integrity_blocked(output_path):
                continue
            title = _safe_str(rec.get("title") or output_path)
            result["proposals"].append({"service": app_name, "action": cmd_name, "title": title, "path": output_path})
            if apply_actions and client.post_command({"name": cmd_name, "path": output_path}):
                result["applied"].append({"service": app_name, "action": cmd_name, "title": title})
    return result


def _path_is_referenced(target: str, active_paths: Optional[set[str]]) -> bool:
    if not target or not active_paths:
        return False
    norm = os.path.normpath(target)
    for ap in active_paths:
        if not ap:
            continue
        nap = os.path.normpath(ap)
        if norm == nap or norm.startswith(nap + os.sep):
            return True
    return False


def _remove_queue_orphan(client: Any, queue_id: Any) -> bool:
    try:
        return bool(
            client.remove_queue_item(
                queue_id,
                remove_from_client=False,
                blocklist=False,
                skip_redownload=True,
            )
        )
    except TypeError:
        return bool(client.remove_queue_item(queue_id, blocklist=False, skip_redownload=True))


def _movie_folder_matches_imported(movie: dict[str, Any], folder_name: str) -> bool:
    """Match a completed movie folder against an imported Radarr movie (sequel/year-safe)."""
    if not movie.get("hasFile"):
        return False
    raw_year = movie.get("year")
    movie_year = ""
    if isinstance(raw_year, int) and not isinstance(raw_year, bool) and 1900 <= raw_year <= 2099:
        movie_year = str(raw_year)
    elif isinstance(raw_year, str) and re.fullmatch(r"(?:19|20)\d\d", raw_year.strip()):
        movie_year = raw_year.strip()
    folder_years = set(RE_YEAR_TOKEN.findall(folder_name))
    if movie_year and folder_years and movie_year not in folder_years:
        return False
    aliases = series_aliases(movie)
    if any(matches_title(alias, folder_name) for alias in aliases):
        return True
    canon = normalize_title(extract_canonical_title(folder_name))
    if not canon:
        return False
    folder_words = set(canon.split())
    folder_nums = extract_title_number_tokens(canon)
    for alias in aliases:
        alias_canon = normalize_title(extract_canonical_title(alias))
        if extract_title_number_tokens(alias_canon or alias) != folder_nums:
            continue
        sig_words = [
            w for w in normalize_title(alias).split()
            if len(w) >= 3 and w not in TITLE_STOPWORDS and not w.isdigit()
        ]
        if len(sig_words) >= 2 and all(w in folder_words for w in sig_words):
            return True
    return False


def run_queue_healing_task(
    *,
    app_name: str,
    client: Any,
    queue_records: Optional[list[dict[str, Any]]],
    first_seen: dict[str, float],
    breaker: RetryCircuitBreaker,
    settings: SyncSettings,
    now: float,
    apply_actions: bool,
    sab_queue: Optional[dict[str, Any]] = None,
    require_sab_queue: bool = False,
    mount_ok: bool = False,
    downloads_dir: str = "",
    prune_first_seen: bool = True,
) -> dict[str, Any]:
    """Propose or apply orphan cleanup or blocklist+search on fatal/stuck queue items."""
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "errors": [],
        "blocked": False,
    }
    if queue_records is None:
        result.update({"ok": False, "blocked": True, "reason": f"{app_name} queue unavailable"})
        return result
    if require_sab_queue and sab_queue is None:
        result.update({"ok": False, "blocked": True, "reason": "sabnzbd queue unavailable (fail-closed)"})
        return result

    slots = (sab_queue.get("slots") or []) if isinstance(sab_queue, dict) else []
    sab_status = sab_status_map(slots) if sab_queue is not None else None
    prefix = f"{app_name}:"
    active_keys: set[str] = set()

    for rec in queue_records:
        if not isinstance(rec, dict):
            continue
        tkey = queue_tracker_key(rec, service=app_name)
        active_keys.add(tkey)
        if is_delayed_queue_record(rec):
            first_seen.pop(tkey, None)
            continue

        qid = rec.get("id")
        if qid is None:
            continue
        nzo_id = str(rec.get("downloadId") or "")
        slot_status = sab_status.get(nzo_id, "") if (sab_status is not None and nzo_id) else ""
        in_flight = (
            (sab_status is not None and nzo_id and nzo_id in sab_status and slot_status != "failed")
            or is_sab_processing_status(slot_status)
            or str(rec.get("trackedDownloadState") or "").strip().lower() in ("downloading", "queued")
            or str(rec.get("status") or "").strip().lower() in ("downloading", "queued")
        )
        title = _safe_str(rec.get("title") or f"queue-{qid}")

        # 1) Stale orphaned queue entry (already moved/imported) -> clean without blocklisting.
        output_path = str(rec.get("outputPath") or "").strip()
        if (
            not in_flight
            and slot_status != "failed"
            and mount_ok
            and not _is_integrity_blocked(output_path)
            and is_orphaned_queue_record(rec, mount_ok=mount_ok, downloads_dir=downloads_dir)
        ):
            result["proposals"].append(
                {
                    "service": app_name,
                    "queue_id": qid,
                    "classification": "orphaned_queue",
                    "action": "cleanup_orphan",
                    "title": title,
                }
            )
            if apply_actions:
                if _remove_queue_orphan(client, qid):
                    result["applied"].append({"service": app_name, "queue_id": qid, "action": "cleanup_orphan", "title": title})
                    first_seen.pop(tkey, None)
                else:
                    result["errors"].append(f"orphan_cleanup_failed:{app_name}:{qid}")
                    result["ok"] = False
            continue

        cls = classify_queue_record(
            rec,
            first_seen=first_seen,
            now=now,
            fatal_grace_sec=settings.fatal_grace_sec,
            stuck_deadman_sec=settings.stuck_deadman_sec,
            service=app_name,
            sab_status=sab_status,
        )
        if cls not in ("fatal_reject", "stuck_deadman"):
            continue
        object_id = rec.get("episodeId") if app_name == "sonarr" else rec.get("movieId")
        valid_object_id = isinstance(object_id, int) and not isinstance(object_id, bool) and object_id > 0
        if valid_object_id:
            key = f"heal:{app_name}:{object_id}"
        else:
            key = f"heal:{app_name}:title:{normalize_title(title) or qid}"
        allowed, _ = breaker.should_attempt(key, now=now)
        if not allowed:
            continue
        result["proposals"].append(
            {
                "service": app_name,
                "queue_id": qid,
                "classification": cls,
                "action": "blocklist_replace",
                "title": title,
            }
        )
        if apply_actions:
            use_explicit_search = valid_object_id and hasattr(client, "post_command")
            ok = client.remove_queue_item(qid, blocklist=True, skip_redownload=use_explicit_search)
            breaker.record_failure(key, now=now)
            if ok:
                first_seen.pop(tkey, None)
                if use_explicit_search:
                    search_cmd = (
                        {"name": "EpisodeSearch", "episodeIds": [object_id]}
                        if app_name == "sonarr"
                        else {"name": "MoviesSearch", "movieIds": [object_id]}
                    )
                    if not client.post_command(search_cmd):
                        result["errors"].append(f"replacement_search_failed:{app_name}:{object_id}")
                        result["ok"] = False
                result["applied"].append({"service": app_name, "queue_id": qid, "action": "blocklist_replace", "title": title})
            else:
                result["errors"].append(f"queue_remove_failed:{app_name}:{qid}")
                result["ok"] = False

    if prune_first_seen:
        for k in list(first_seen):
            if k.startswith(prefix) and k not in active_keys:
                first_seen.pop(k, None)
    return result


def _series_folder_files(series_path: Optional[str]) -> Optional[list[str]]:
    if not series_path or not os.path.isdir(series_path) or os.path.islink(series_path):
        return None
    try:
        files: list[str] = []
        for _root, _dirs, filenames in os.walk(series_path, followlinks=False):
            for name in filenames:
                low = name.lower()
                if low.endswith(VIDEO_EXTENSIONS):
                    files.append(low)
        return files
    except OSError:
        return None


def _run_sonarr_episode_backlog_search(
    *,
    client: Any,
    items: list[dict[str, Any]],
    breaker: RetryCircuitBreaker,
    now: float,
    apply_actions: bool,
    max_per_cycle: int,
    quality_profiles: dict[int, str],
    queued_episode_ids: set[int],
    sab_filenames: list[str],
    fresh_delay_sec: float,
    fresh_window_sec: float,
    fresh_retry_sec: float,
    discovery_time_budget_sec: float,
    discovery_fast_fail_errors: int,
    mount_ok: bool,
    now_utc_dt: datetime.datetime,
    fresh_state: Optional[dict[str, float]],
    prune_resolved: bool,
    episode_grace_period_sec: float = 1800.0,
    lockout_sec: Optional[float] = None,
    discovery_cache: Optional[dict[str, Any]] = None,
    discovery_cache_ttl_sec: float = 300.0,
    discovery_retry_delay_sec: float = 60.0,
    now_mono: Optional[float] = None,
    mono_fn: Optional[Callable[[], float]] = None,
    defer_alert_mark: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "lockout_alerts": [],
        "errors": [],
        "blocked": False,
        "discovery_incomplete": False,
    }
    ep_fresh = fresh_state if fresh_state is not None else {}
    clock_fn = mono_fn if mono_fn is not None else time.monotonic
    cur_mono = float(clock_fn()) if now_mono is None else float(now_mono)
    ttl_sec = max(0.0, float(discovery_cache_ttl_sec))
    retry_delay_sec = max(0.0, float(discovery_retry_delay_sec))
    grace_sec = max(0.0, float(episode_grace_period_sec))
    eff_lockout = breaker.lockout_sec if lockout_sec is None else max(0.0, float(lockout_sec))
    eff_long_lockout = max(eff_lockout, breaker.long_lockout_sec)

    series_entries: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    cached_files: dict[int, Optional[list[str]]] = {}
    discovery_completed = True
    cache_hit = False
    if isinstance(discovery_cache, dict):
        raw_ts = discovery_cache.get("timestamp")
        raw_retry = discovery_cache.get("retry_after_mono")
        raw_eps = discovery_cache.get("series_episodes")
        raw_files = discovery_cache.get("series_files")
        if isinstance(raw_files, dict):
            cached_files = raw_files
        else:
            discovery_cache["series_files"] = cached_files
        # timestamp == 0.0 is an explicit cache reset sentinel for tests/manual refresh.
        if raw_ts is not None and float(raw_ts) != 0.0:
            in_backoff = raw_retry is not None and cur_mono < float(raw_retry)
            fresh_cache = (cur_mono - float(raw_ts)) <= ttl_sec and isinstance(raw_eps, dict) and bool(raw_eps)
            if in_backoff and not (isinstance(raw_eps, dict) and raw_eps):
                result["discovery_incomplete"] = True
                result["ok"] = False
                return result
            if fresh_cache or in_backoff:
                cache_hit = True
                series_entries = list(raw_eps.values())  # type: ignore[union-attr]
                discovery_completed = False

    if not cache_hit:
        # Anchor deadline on clock_fn independently of an injected cache timestamp so small
        # synthetic now_mono values never trip against real uptime while real slow calls still time out.
        budget_start = cur_mono if now_mono is None else float(clock_fn())
        deadline = budget_start + max(1.0, float(discovery_time_budget_sec))
        consecutive_errors = 0
        new_eps: dict[int, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
        new_files: dict[int, Optional[list[str]]] = {}
        fast_failed = False

        for series in items:
            if not isinstance(series, dict) or not series.get("monitored", False):
                continue
            series_id = series.get("id")
            if series_id is None:
                continue
            if float(clock_fn()) >= deadline:
                discovery_completed = False
                result["discovery_incomplete"] = True
                break
            sid_int = int(series_id)
            episodes = client.episodes(sid_int) if hasattr(client, "episodes") else None
            if episodes is None:
                discovery_completed = False
                result["discovery_incomplete"] = True
                consecutive_errors += 1
                result["errors"].append(f"episodes_unavailable:sonarr:{series_id}")
                if consecutive_errors >= max(1, int(discovery_fast_fail_errors)):
                    result["discovery_incomplete"] = True
                    result["ok"] = False
                    fast_failed = True
                    break
                continue
            consecutive_errors = 0
            new_eps[sid_int] = (series, episodes)
            if mount_ok:
                new_files[sid_int] = _series_folder_files(str(series.get("path") or ""))

        if fast_failed:
            if isinstance(discovery_cache, dict):
                discovery_cache["timestamp"] = cur_mono - max(0.0, ttl_sec - retry_delay_sec)
                discovery_cache["retry_after_mono"] = cur_mono + retry_delay_sec
            return result

        if isinstance(discovery_cache, dict):
            discovery_cache["series_episodes"] = new_eps
            discovery_cache["series_files"] = new_files
            cached_files = new_files
            if discovery_completed:
                discovery_cache["timestamp"] = cur_mono
                discovery_cache["retry_after_mono"] = 0.0
            else:
                discovery_cache["timestamp"] = cur_mono - max(0.0, ttl_sec - retry_delay_sec)
                discovery_cache["retry_after_mono"] = cur_mono + retry_delay_sec
        else:
            cached_files = new_files
        series_entries = list(new_eps.values())

    still_missing: set[str] = set()
    searches = 0
    breaker_snapshot = breaker.export()

    for series, episodes in series_entries:
        series_id = series.get("id")
        if series_id is None:
            continue
        sid_int = int(series_id)
        title = _safe_str(series.get("title") or f"series-{series_id}")
        if not mount_ok:
            s_files = None
        elif sid_int in cached_files:
            s_files = cached_files[sid_int]
        else:
            s_files = _series_folder_files(str(series.get("path") or ""))
            cached_files[sid_int] = s_files
        pending_lockouts: list[tuple[int, str, str, dict[str, Any]]] = []

        for ep in episodes:
            if not isinstance(ep, dict):
                continue
            ep_id = ep.get("id")
            if ep_id is None:
                continue
            ep_key = f"backlog:sonarr:ep:{ep_id}"
            season = int(ep.get("seasonNumber") or 0)
            number = int(ep.get("episodeNumber") or 0)
            if ep.get("hasFile"):
                breaker.record_success(ep_key)
                ep_fresh.pop(ep_key, None)
                continue
            if not ep.get("monitored", False) or season == 0:
                continue
            air_str = str(ep.get("airDateUtc") or "").strip()
            if not air_str:
                continue
            air_dt = parse_iso_date(air_str)
            if air_dt == FAR_FUTURE:
                continue
            age_since_air = (now_utc_dt - air_dt).total_seconds()
            if age_since_air < fresh_delay_sec:
                continue
            if int(ep_id) in queued_episode_ids:
                still_missing.add(ep_key)
                continue

            ep_tag = f"S{season:02d}E{number:02d}"
            ep_boundary_re = re.compile(rf"(?:^|\D){re.escape(ep_tag.lower())}(?:\D|$)")
            if any(ep_boundary_re.search(fn.lower()) and matches_title(title, fn) for fn in sab_filenames if fn):
                still_missing.add(ep_key)
                continue
            if s_files and any(ep_boundary_re.search(fn) for fn in s_files):
                ep["hasFile"] = True
                breaker.record_success(ep_key)
                ep_fresh.pop(ep_key, None)
                continue

            still_missing.add(ep_key)

            # Fresh release window (4h-48h): silent periodic EpisodeSearch, no lockout alert.
            if age_since_air < fresh_window_sec:
                last_probe = float(ep_fresh.get(ep_key, 0.0))
                if last_probe > 0.0 and (now - last_probe) < fresh_retry_sec:
                    continue
                if searches >= max_per_cycle:
                    continue
                cmd = {"name": "EpisodeSearch", "episodeIds": [int(ep_id)]}
                result["proposals"].append(
                    {"service": "sonarr", "id": ep_id, "series_id": series_id, "title": f"{title} {ep_tag}", "command": "EpisodeSearch", "fresh_probe": True}
                )
                searches += 1
                if apply_actions:
                    if client.post_command(cmd):
                        ep_fresh[ep_key] = now
                        result["applied"].append({"service": "sonarr", "id": ep_id, "title": f"{title} {ep_tag}", "fresh_probe": True})
                    else:
                        result["errors"].append(f"episode_search_failed:sonarr:{ep_id}")
                        result["ok"] = False
                continue

            if apply_actions:
                first_seen = breaker.ensure_first_seen(ep_key, now=now)
            else:
                existing_entry = breaker_snapshot.get(ep_key) or {}
                raw_fs = existing_entry.get("first_seen")
                first_seen = float(raw_fs) if isinstance(raw_fs, (int, float)) and not isinstance(raw_fs, bool) else now
            if grace_sec > 0.0 and max(0.0, now - first_seen) < grace_sec:
                continue

            allowed, reason = breaker.should_attempt(ep_key, now=now, lockout_sec=eff_lockout)
            if not allowed:
                if reason == "locked_out" and breaker.can_emit_lockout_alert(ep_key, now=now):
                    entry = breaker.export().get(ep_key) or {}
                    pending_lockouts.append((int(ep_id), ep_key, ep_tag, entry))
                continue
            if searches >= max_per_cycle:
                continue
            cmd = {"name": "EpisodeSearch", "episodeIds": [int(ep_id)]}
            result["proposals"].append(
                {"service": "sonarr", "id": ep_id, "series_id": series_id, "title": f"{title} {ep_tag}", "command": "EpisodeSearch"}
            )
            searches += 1
            if apply_actions:
                ok = client.post_command(cmd)
                if ok:
                    breaker.record_failure(ep_key, now=now)
                    result["applied"].append({"service": "sonarr", "id": ep_id, "title": f"{title} {ep_tag}"})
                else:
                    result["errors"].append(f"episode_search_failed:sonarr:{ep_id}")
                    result["ok"] = False

        if pending_lockouts:
            verified_lockouts: list[tuple[int, str, str, dict[str, Any]]] = []
            for ep_id, ep_key, ep_tag, entry in pending_lockouts:
                if hasattr(client, "episode"):
                    fresh_ep = client.episode(ep_id)
                    if isinstance(fresh_ep, dict) and fresh_ep.get("hasFile"):
                        breaker.record_success(ep_key)
                        ep_fresh.pop(ep_key, None)
                        continue
                verified_lockouts.append((ep_id, ep_key, ep_tag, entry))
            if verified_lockouts:
                earliest = min(float(e.get("last_attempt") or now) for _i, _k, _t, e in verified_lockouts)
                resume_ts = int(earliest + eff_long_lockout)
                pid = series.get("qualityProfileId")
                p_name = _safe_str(quality_profiles.get(int(pid), "")) if isinstance(pid, (int, float)) and not isinstance(pid, bool) else ""
                tags = [t for _i, _k, t, _e in verified_lockouts]
                alert_title = f"{title} {tags[0]}" if len(tags) == 1 else f"{title} · {len(tags)} episodes"
                result["lockout_alerts"].append(
                    {
                        "service": "sonarr",
                        "id": series_id,
                        "episode_ids": [i for i, _k, _t, _e in verified_lockouts],
                        "episode_tags": tags,
                        "breaker_keys": [k for _i, k, _t, _e in verified_lockouts],
                        "title": alert_title,
                        "resume_ts": resume_ts,
                        "profile_name": p_name,
                        "tvdb_id": series.get("tvdbId"),
                    }
                )
                if not defer_alert_mark:
                    for _i, ep_key, _t, _e in verified_lockouts:
                        breaker.mark_lockout_alert_sent(ep_key)

    if prune_resolved and discovery_completed:
        for key in list(breaker.export()):
            if key.startswith("backlog:sonarr:ep:") and key not in still_missing:
                breaker.record_success(key)
        for key in list(ep_fresh):
            if key.startswith("backlog:sonarr:ep:") and key not in still_missing:
                ep_fresh.pop(key, None)
    return result


def run_backlog_search_task(
    *,
    app_name: str,
    client: Any,
    items: Optional[list[dict[str, Any]]],
    breaker: RetryCircuitBreaker,
    now: float,
    apply_actions: bool,
    max_per_cycle: int = 5,
    quality_profiles: Optional[dict[int, str]] = None,
    episode_level: bool = False,
    queued_episode_ids: Optional[set[int]] = None,
    queued_movie_ids: Optional[set[int]] = None,
    sab_filenames: Optional[list[str]] = None,
    fresh_delay_sec: float = 4 * 3600.0,
    fresh_window_sec: float = 48 * 3600.0,
    fresh_retry_sec: float = 4 * 3600.0,
    discovery_time_budget_sec: float = 45.0,
    discovery_fast_fail_errors: int = 3,
    mount_ok: bool = True,
    now_utc_dt: Optional[datetime.datetime] = None,
    fresh_state: Optional[dict[str, float]] = None,
    prune_resolved: bool = True,
    require_queue: bool = False,
    episode_grace_period_sec: float = 1800.0,
    lockout_sec: Optional[float] = None,
    discovery_cache: Optional[dict[str, Any]] = None,
    discovery_cache_ttl_sec: float = 300.0,
    discovery_retry_delay_sec: float = 60.0,
    now_mono: Optional[float] = None,
    mono_fn: Optional[Callable[[], float]] = None,
    defer_alert_mark: bool = False,
) -> dict[str, Any]:
    """Propose or trigger cooldown-gated searches for monitored missing items."""
    if items is None:
        return {
            "enabled": True,
            "dry_run": not apply_actions,
            "proposals": [],
            "applied": [],
            "lockout_alerts": [],
            "blocked": True,
            "reason": f"{app_name} library unavailable",
        }
    if require_queue and (
        (app_name == "sonarr" and episode_level and queued_episode_ids is None)
        or (app_name == "radarr" and queued_movie_ids is None)
    ):
        return {
            "enabled": True,
            "dry_run": not apply_actions,
            "proposals": [],
            "applied": [],
            "lockout_alerts": [],
            "blocked": True,
            "reason": f"{app_name} queue unavailable",
        }

    profiles = quality_profiles or {}
    if app_name == "sonarr" and episode_level:
        cur_dt = now_utc_dt if isinstance(now_utc_dt, datetime.datetime) else datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
        if cur_dt.tzinfo is None:
            cur_dt = cur_dt.replace(tzinfo=datetime.timezone.utc)
        return _run_sonarr_episode_backlog_search(
            client=client,
            items=items,
            breaker=breaker,
            now=now,
            apply_actions=apply_actions,
            max_per_cycle=max_per_cycle,
            quality_profiles=profiles,
            queued_episode_ids=queued_episode_ids or set(),
            sab_filenames=sab_filenames or [],
            fresh_delay_sec=fresh_delay_sec,
            fresh_window_sec=fresh_window_sec,
            fresh_retry_sec=fresh_retry_sec,
            discovery_time_budget_sec=discovery_time_budget_sec,
            discovery_fast_fail_errors=discovery_fast_fail_errors,
            mount_ok=mount_ok,
            now_utc_dt=cur_dt,
            fresh_state=fresh_state,
            prune_resolved=prune_resolved,
            episode_grace_period_sec=episode_grace_period_sec,
            lockout_sec=lockout_sec,
            discovery_cache=discovery_cache,
            discovery_cache_ttl_sec=discovery_cache_ttl_sec,
            discovery_retry_delay_sec=discovery_retry_delay_sec,
            now_mono=now_mono,
            mono_fn=mono_fn,
            defer_alert_mark=defer_alert_mark,
        )

    eff_lockout = breaker.lockout_sec if lockout_sec is None else max(0.0, float(lockout_sec))
    eff_long_lockout = max(eff_lockout, breaker.long_lockout_sec)
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "lockout_alerts": [],
        "errors": [],
        "blocked": False,
    }
    queued_movies = queued_movie_ids or set()
    for item in items:
        if len(result["proposals"]) >= max_per_cycle:
            break
        if not isinstance(item, dict) or not item.get("monitored", False):
            continue
        item_id = item.get("id")
        if item_id is None:
            continue
        is_missing = False
        if app_name == "radarr":
            status = str(item.get("status", "released")).lower()
            is_released = bool(item.get("isAvailable", True)) and status not in ("announced", "tba", "in cinemas")
            is_missing = not bool(item.get("hasFile", False)) and is_released and int(item_id) not in queued_movies
        else:
            stats = item.get("statistics") or {}
            is_missing = int(stats.get("episodeFileCount", 0) or 0) < int(stats.get("episodeCount", 0) or 0)
        if not is_missing:
            continue
        title = _safe_str(item.get("title") or f"item-{item_id}")
        key = f"backlog:{app_name}:{item_id}"
        allowed, reason = breaker.should_attempt(key, now=now, lockout_sec=eff_lockout)
        if not allowed:
            if reason == "locked_out" and breaker.can_emit_lockout_alert(key, now=now):
                entry = breaker.export().get(key) or {}
                last_att = float(entry.get("last_attempt") or now)
                resume_ts = int(last_att + eff_long_lockout)
                pid = item.get("qualityProfileId")
                p_name = _safe_str(profiles.get(int(pid), "")) if isinstance(pid, (int, float)) and not isinstance(pid, bool) else ""
                result["lockout_alerts"].append(
                    {
                        "service": app_name,
                        "id": item_id,
                        "breaker_keys": [key],
                        "title": title,
                        "resume_ts": resume_ts,
                        "profile_name": p_name,
                        "tmdb_id": item.get("tmdbId"),
                        "tvdb_id": item.get("tvdbId"),
                    }
                )
                if not defer_alert_mark:
                    breaker.mark_lockout_alert_sent(key)
            continue
        cmd = (
            {"name": "MoviesSearch", "movieIds": [int(item_id)]}
            if app_name == "radarr"
            else {"name": "SeriesSearch", "seriesId": int(item_id)}
        )
        result["proposals"].append({"service": app_name, "id": item_id, "title": title, "command": cmd["name"]})
        if apply_actions:
            ok = client.post_command(cmd)
            if ok:
                breaker.record_failure(key, now=now)
                result["applied"].append({"service": app_name, "id": item_id, "title": title})
            else:
                result["errors"].append(f"search_failed:{app_name}:{item_id}")
                result["ok"] = False
    return result


def _item_provider_keys(item: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    pids = item.get("ProviderIds") or item.get("providerIds") or {}
    if isinstance(pids, dict):
        for k in ("Tmdb", "tmdb", "Tvdb", "tvdb", "Imdb", "imdb"):
            if pids.get(k):
                keys.add(f"{k.lower()}:{str(pids[k]).strip().lower()}")
    for direct, label in (("tmdbId", "tmdb"), ("tvdbId", "tvdb"), ("imdbId", "imdb")):
        if item.get(direct):
            keys.add(f"{label}:{str(item[direct]).strip().lower()}")
    return keys


def _resolve_fav_parent_keys(
    jellyfin: Any,
    fav: dict[str, Any],
    series_key_map: dict[str, set[str]],
) -> Optional[set[str]]:
    sid = str(fav.get("SeriesId") or "").strip()
    if not sid:
        return None
    parent_keys = series_key_map.get(sid)
    if not parent_keys and hasattr(jellyfin, "items_by_ids"):
        fetched = jellyfin.items_by_ids([sid], fields="ProviderIds,Path")
        if isinstance(fetched, list) and fetched and isinstance(fetched[0], dict):
            parent_keys = identity_keys(fetched[0])
            series_key_map[sid] = parent_keys
    return parent_keys if parent_keys else None


def collect_all_favorite_keys(
    jellyfin: Any,
    excluded_usernames: frozenset[str],
) -> tuple[Optional[set[str]], str]:
    """Read Movie/Series/Season/Episode favorite identity keys across all active human users (fail-closed)."""
    if not getattr(jellyfin, "configured", False):
        return set(), ""
    users = jellyfin.users()
    if not isinstance(users, list):
        return None, "jellyfin_users_unavailable"
    excl = {u.strip().lower() for u in excluded_usernames}
    series_key_map: dict[str, set[str]] = {}
    if hasattr(jellyfin, "items"):
        jf_series = jellyfin.items(item_types="Series")
        if jf_series is None:
            return None, "jellyfin_series_unavailable"
        if isinstance(jf_series, list):
            for s in jf_series:
                if isinstance(s, dict) and s.get("Id"):
                    series_key_map[str(s["Id"])] = identity_keys(s)
    fav_keys: set[str] = set()
    human_count = 0
    for user in users:
        if not isinstance(user, dict) or not user.get("Id"):
            return None, "jellyfin_user_malformed"
        uname = str(user.get("Name") or "").strip().lower()
        if uname in excl:
            continue
        policy = user.get("Policy") if isinstance(user.get("Policy"), dict) else {}
        if bool(policy.get("IsDisabled", False)):
            continue
        human_count += 1
        uid = str(user["Id"])
        if hasattr(jellyfin, "user_all_favorites"):
            favs = jellyfin.user_all_favorites(uid)
            if not isinstance(favs, list):
                return None, "jellyfin_favorites_unavailable"
        else:
            base_favs = jellyfin.user_favorites(uid)
            if not isinstance(base_favs, list):
                return None, "jellyfin_favorites_unavailable"
            favs = list(base_favs)
            if hasattr(jellyfin, "user_episode_favorites"):
                ep_favs = jellyfin.user_episode_favorites(uid)
                if not isinstance(ep_favs, list):
                    return None, "jellyfin_favorites_unavailable"
                favs.extend(ep_favs)
        for fav in favs:
            if not isinstance(fav, dict):
                continue
            itype = str(fav.get("Type") or "")
            ik = identity_keys(fav)
            if itype in ("Season", "Episode"):
                pkeys = _resolve_fav_parent_keys(jellyfin, fav, series_key_map)
                if not pkeys:
                    return None, "favorite_parent_unresolved"
                fav_keys.update(pkeys)
            elif itype == "Series" and fav.get("Id") and ik:
                series_key_map[str(fav["Id"])] = ik
            fav_keys.update(ik)
    if human_count == 0:
        return None, "no_active_human_users"
    return fav_keys, ""


def run_favorite_sync_task(
    *,
    jellyfin: Any,
    radarr: Any,
    sonarr: Any,
    excluded_usernames: frozenset[str],
    favorite_tag: str,
    apply_actions: bool,
    remove_unfavorited: bool = False,
    verify_readback: bool = False,
) -> dict[str, Any]:
    """Propagate Jellyfin user favorites (Movie/Series/Season/Episode) as protection tags in Radarr/Sonarr."""
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "errors": [],
        "blocked": False,
    }
    users = jellyfin.users() if getattr(jellyfin, "configured", False) else None
    if not isinstance(users, list):
        result["ok"] = False
        result["blocked"] = True
        result["reason"] = "jellyfin users unavailable"
        return result

    excl = {u.strip().lower() for u in excluded_usernames}
    series_key_map: dict[str, set[str]] = {}
    if hasattr(jellyfin, "items"):
        jf_series = jellyfin.items(item_types="Series")
        if jf_series is None:
            result["ok"] = False
            result["blocked"] = True
            result["reason"] = "jellyfin series unavailable"
            return result
        if isinstance(jf_series, list):
            for s in jf_series:
                if isinstance(s, dict) and s.get("Id"):
                    series_key_map[str(s["Id"])] = identity_keys(s)

    fav_movie_keys: set[str] = set()
    fav_series_keys: set[str] = set()
    fav_movie_titles_fallback: set[str] = set()
    fav_series_titles_fallback: set[str] = set()
    human_user_count = 0

    for user in users:
        if not isinstance(user, dict):
            result["ok"] = False
            result["blocked"] = True
            result["reason"] = "jellyfin user malformed"
            return result
        uname = str(user.get("Name") or "").strip().lower()
        uid = str(user.get("Id") or "").strip()
        if not uid or uname in excl:
            continue
        policy = user.get("Policy") if isinstance(user.get("Policy"), dict) else {}
        if bool(policy.get("IsDisabled", False)):
            continue
        human_user_count += 1
        if hasattr(jellyfin, "user_all_favorites"):
            favs = jellyfin.user_all_favorites(uid)
            if not isinstance(favs, list):
                result["ok"] = False
                result["blocked"] = True
                result["reason"] = "jellyfin user favorites unavailable"
                return result
        else:
            favs_base = jellyfin.user_favorites(uid)
            if not isinstance(favs_base, list):
                result["ok"] = False
                result["blocked"] = True
                result["reason"] = "jellyfin user favorites unavailable"
                return result
            favs = list(favs_base)
            if hasattr(jellyfin, "user_episode_favorites"):
                ep_favs = jellyfin.user_episode_favorites(uid)
                if not isinstance(ep_favs, list):
                    result["ok"] = False
                    result["blocked"] = True
                    result["reason"] = "jellyfin user episode favorites unavailable"
                    return result
                favs.extend(ep_favs)
        for fav in favs:
            if not isinstance(fav, dict):
                continue
            itype = str(fav.get("Type") or "")
            ik = identity_keys(fav)
            if itype == "Movie":
                if ik:
                    fav_movie_keys.update(ik)
                elif fav.get("Name"):
                    fav_movie_titles_fallback.add(normalize_title(str(fav["Name"])))
            elif itype == "Series":
                if ik:
                    fav_series_keys.update(ik)
                    if fav.get("Id"):
                        series_key_map[str(fav["Id"])] = ik
                elif fav.get("Name"):
                    fav_series_titles_fallback.add(normalize_title(str(fav["Name"])))
            elif itype in ("Season", "Episode"):
                pkeys = _resolve_fav_parent_keys(jellyfin, fav, series_key_map)
                if not pkeys:
                    result["ok"] = False
                    result["blocked"] = True
                    result["reason"] = "favorite_parent_unresolved"
                    return result
                fav_series_keys.update(pkeys)
            else:
                # Legacy untyped stub entries: populate both movie/series keys (fallback to title only when keyless).
                if ik:
                    fav_movie_keys.update(ik)
                    fav_series_keys.update(ik)
                elif fav.get("Name"):
                    nt = normalize_title(str(fav["Name"]))
                    fav_movie_titles_fallback.add(nt)
                    fav_series_titles_fallback.add(nt)

    if human_user_count == 0:
        result["ok"] = False
        result["blocked"] = True
        result["reason"] = "no active human jellyfin users"
        return result

    has_any_fav = bool(fav_movie_keys or fav_series_keys or fav_movie_titles_fallback or fav_series_titles_fallback)
    if not has_any_fav and not remove_unfavorited:
        return result

    for app_name, client, endpoint, fk, ft_fallback in (
        ("radarr", radarr, "/api/v3/movie", fav_movie_keys, fav_movie_titles_fallback),
        ("sonarr", sonarr, "/api/v3/series", fav_series_keys, fav_series_titles_fallback),
    ):
        if not client.configured:
            continue
        items = client.library(endpoint)
        tag_map = client.tags()
        if items is None or tag_map is None:
            result["ok"] = False
            result["blocked"] = True
            result["reason"] = f"{app_name} library/tags unavailable"
            result["errors"].append(f"{app_name}:library_or_tags_unavailable")
            continue
        fav_tag_id = next(
            (
                tid
                for tid, lbl in tag_map.items()
                if not isinstance(tid, bool) and isinstance(lbl, str) and lbl.strip().lower() == favorite_tag
            ),
            None,
        )
        tag_create_failed = False
        pending_readback: list[tuple[dict[str, Any], bool]] = []
        for item in items:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            ik_item = identity_keys(item)
            nt_item = normalize_title(str(item.get("title") or ""))
            matched = bool(ik_item & fk) or (bool(nt_item) and nt_item in ft_fallback)
            existing_tags = list(item.get("tags") or [])
            has_tag = fav_tag_id is not None and fav_tag_id in existing_tags
            title = _safe_str(item.get("title") or f"item-{item['id']}")
            if matched and not has_tag:
                result["proposals"].append({"service": app_name, "id": item["id"], "title": title, "tag": favorite_tag, "action": "add"})
                if apply_actions:
                    if tag_create_failed:
                        continue
                    if fav_tag_id is None:
                        tid = client.ensure_tag(favorite_tag)
                        if tid is None or isinstance(tid, bool):
                            result["ok"] = False
                            result["errors"].append(f"{app_name}:ensure_tag_failed")
                            tag_create_failed = True
                            continue
                        fav_tag_id = int(tid)
                    updated = {**item, "tags": sorted(set(existing_tags) | {fav_tag_id})}
                    if client.update_item(f"{endpoint}/{item['id']}", updated):
                        entry = {"service": app_name, "id": item["id"], "title": title, "tag": favorite_tag, "action": "add"}
                        if verify_readback:
                            pending_readback.append((entry, True))
                        else:
                            result["applied"].append(entry)
                    else:
                        result["ok"] = False
                        result["errors"].append(f"{app_name}:update_failed:{item['id']}")
            elif remove_unfavorited and not matched and has_tag:
                result["proposals"].append({"service": app_name, "id": item["id"], "title": title, "tag": favorite_tag, "action": "remove"})
                if apply_actions:
                    updated = {**item, "tags": sorted(t for t in existing_tags if t != fav_tag_id)}
                    if client.update_item(f"{endpoint}/{item['id']}", updated):
                        entry = {"service": app_name, "id": item["id"], "title": title, "tag": favorite_tag, "action": "remove"}
                        if verify_readback:
                            pending_readback.append((entry, False))
                        else:
                            result["applied"].append(entry)
                    else:
                        result["ok"] = False
                        result["errors"].append(f"{app_name}:update_failed:{item['id']}")
        if verify_readback and pending_readback:
            fresh_items = client.library(endpoint)
            if not isinstance(fresh_items, list):
                result["ok"] = False
                result["errors"].append(f"{app_name}:readback_unavailable")
                continue
            fresh_by_id = {
                it["id"]: it
                for it in fresh_items
                if isinstance(it, dict) and it.get("id") is not None
            }
            for entry, expect_present in pending_readback:
                fresh = fresh_by_id.get(entry["id"])
                fresh_tags = fresh.get("tags") if isinstance(fresh, dict) and isinstance(fresh.get("tags"), list) else None
                if fresh_tags is None or ((fav_tag_id in fresh_tags) != expect_present):
                    result["ok"] = False
                    result["errors"].append(f"{app_name}:readback_mismatch:{entry['id']}")
                else:
                    result["applied"].append(entry)
    return result


def _extract_provider_id(pids: Any, name: str) -> str:
    if not isinstance(pids, dict):
        return ""
    raw = pids.get(name) or pids.get(name.capitalize())
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else ""
    return str(raw or "").strip().lower()


def run_maintainerr_guard_task(
    *,
    maintainerr: Any,
    radarr: Any,
    sonarr: Any,
    protected_tags: frozenset[str],
    apply_actions: bool,
    min_age_days: int = 0,
    jellyfin: Any = None,
    excluded_usernames: frozenset[str] = frozenset(),
    now: Optional[Any] = None,
) -> dict[str, Any]:
    """Ensure protected/favorite, recently imported, or active-stream items stay excluded/removed in Maintainerr."""
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "collection_removals": [],
        "skipped_unresolved": [],
        "errors": [],
        "partial_outage": False,
        "blocked": False,
    }
    if not maintainerr.configured:
        result["blocked"] = True
        result["ok"] = False
        result["reason"] = "maintainerr not configured"
        return result
    if hasattr(maintainerr, "execution_status"):
        exec_status = maintainerr.execution_status()
        if not isinstance(exec_status, dict) or exec_status.get("processingQueue"):
            result["blocked"] = True
            result["ok"] = False
            result["reason"] = "maintainerr_busy_or_unavailable"
            return result
    zero_rule_groups = False
    existing: Optional[list[dict[str, Any]]]
    if hasattr(maintainerr, "rule_groups") and hasattr(maintainerr, "rule_exclusions"):
        rg_list = maintainerr.rule_groups()
        if not isinstance(rg_list, list):
            result["blocked"] = True
            result["ok"] = False
            result["reason"] = "maintainerr rule groups unavailable"
            return result
        if not rg_list:
            # Maintainerr 3.34.0 returns [] for param-less GET /api/rules/exclusion even with
            # global exclusions present; check targeted ?mediaServerId=<id> per candidate below.
            zero_rule_groups = True
            existing = []
        else:
            existing = maintainerr.exclusions()
    else:
        existing = maintainerr.exclusions()
    if existing is None:
        result["blocked"] = True
        result["ok"] = False
        result["reason"] = "maintainerr exclusions unavailable"
        return result

    collections: Optional[list[dict[str, Any]]] = None
    if hasattr(maintainerr, "collections_with_media") and hasattr(maintainerr, "all_collection_media"):
        collections = maintainerr.collections_with_media()
        if not isinstance(collections, list):
            result["blocked"] = True
            result["ok"] = False
            result["reason"] = "maintainerr collections unavailable"
            return result

    cur_now = now if isinstance(now, datetime.datetime) else datetime.datetime.now(datetime.timezone.utc)
    if cur_now.tzinfo is None:
        cur_now = cur_now.replace(tzinfo=datetime.timezone.utc)
    min_age_sec = max(0, int(min_age_days)) * 86400.0

    # Read Jellyfin watch/favorite/session state without silently swallowing outages
    excl_users = {u.strip().lower() for u in excluded_usernames}
    jf_id_keys: dict[str, set[str]] = {}
    jf_movie_ids_by_key: dict[str, set[str]] = {}
    jf_series_ids_by_key: dict[str, set[str]] = {}
    series_keys_by_id: dict[str, set[str]] = {}
    fav_keys: set[str] = set()
    ep_fav_series_names: set[str] = set()
    stream_keys: set[str] = set()
    stream_names: set[str] = set()
    watch_missing = False
    streams_missing = False

    if jellyfin is not None and getattr(jellyfin, "configured", False):
        if hasattr(jellyfin, "items"):
            jf_catalog = jellyfin.items(item_types="Movie,Series")
            if not isinstance(jf_catalog, list):
                watch_missing = True
            else:
                for jf_it in jf_catalog:
                    if not isinstance(jf_it, dict) or not jf_it.get("Id"):
                        continue
                    jid = str(jf_it["Id"]).strip()
                    jk = identity_keys(jf_it)
                    if not jid or not jk:
                        continue
                    jf_id_keys.setdefault(jid, set()).update(jk)
                    jtype = str(jf_it.get("Type") or "").strip().lower()
                    if jtype == "movie":
                        for k in jk:
                            jf_movie_ids_by_key.setdefault(k, set()).add(jid)
                    elif jtype == "series":
                        series_keys_by_id[jid] = jk
                        for k in jk:
                            jf_series_ids_by_key.setdefault(k, set()).add(jid)
                    else:
                        # Legacy item mock omitting Type: index under both maps carefully
                        series_keys_by_id.setdefault(jid, jk)
                        for k in jk:
                            jf_movie_ids_by_key.setdefault(k, set()).add(jid)
                            jf_series_ids_by_key.setdefault(k, set()).add(jid)
        if hasattr(jellyfin, "user_watch_items") or hasattr(jellyfin, "user_all_favorites") or hasattr(jellyfin, "user_episode_favorites"):
            jf_users = jellyfin.users()
            if not isinstance(jf_users, list):
                watch_missing = True
            else:
                active_humans = 0
                for user in jf_users:
                    if not isinstance(user, dict):
                        watch_missing = True
                        break
                    uname = str(user.get("Name") or "").strip().lower()
                    uid = str(user.get("Id") or "").strip()
                    if not uid or uname in excl_users:
                        continue
                    policy = user.get("Policy") if isinstance(user.get("Policy"), dict) else {}
                    if bool(policy.get("IsDisabled", False)):
                        continue
                    active_humans += 1
                    if hasattr(jellyfin, "user_watch_items"):
                        items_w = jellyfin.user_watch_items(uid)
                        if not isinstance(items_w, list):
                            watch_missing = True
                            break
                        for it in items_w:
                            if not isinstance(it, dict):
                                continue
                            itype = str(it.get("Type") or "")
                            ik = identity_keys(it)
                            jid = str(it.get("Id") or "").strip()
                            if jid and ik:
                                jf_id_keys.setdefault(jid, set()).update(ik)
                                if itype == "Movie":
                                    for k in ik:
                                        jf_movie_ids_by_key.setdefault(k, set()).add(jid)
                                elif itype == "Series":
                                    series_keys_by_id[jid] = ik
                                    for k in ik:
                                        jf_series_ids_by_key.setdefault(k, set()).add(jid)
                        for it in items_w:
                            if not isinstance(it, dict):
                                continue
                            itype = str(it.get("Type") or "")
                            ud_raw = it.get("UserData")
                            if itype in ("Movie", "Series", "Season", "Episode") and not isinstance(ud_raw, dict):
                                watch_missing = True
                                break
                            ud = ud_raw if isinstance(ud_raw, dict) else {}
                            ik = identity_keys(it)
                            jid = str(it.get("Id") or "").strip()
                            is_fav = bool(ud.get("IsFavorite", False))
                            if itype in ("Season", "Episode"):
                                pkeys = series_keys_by_id.get(str(it.get("SeriesId") or "").strip()) or set()
                                if jid and pkeys:
                                    jf_id_keys.setdefault(jid, set()).update(pkeys)
                                if is_fav:
                                    if not pkeys:
                                        watch_missing = True
                                        break
                                    fav_keys.update(pkeys)
                            if is_fav:
                                fav_keys.update(ik)
                        if watch_missing:
                            break
                    elif hasattr(jellyfin, "user_all_favorites"):
                        favs = jellyfin.user_all_favorites(uid)
                        if not isinstance(favs, list):
                            watch_missing = True
                            break
                        for fav in favs:
                            if not isinstance(fav, dict):
                                continue
                            ik = identity_keys(fav)
                            fav_keys.update(ik)
                            if str(fav.get("Type") or "") in ("Season", "Episode"):
                                pkeys = _resolve_fav_parent_keys(jellyfin, fav, series_keys_by_id)
                                if not pkeys:
                                    watch_missing = True
                                    break
                                fav_keys.update(pkeys)
                        if watch_missing:
                            break
                    else:
                        ep_favs = jellyfin.user_episode_favorites(uid)
                        if not isinstance(ep_favs, list):
                            watch_missing = True
                            break
                        for ef in ep_favs:
                            if isinstance(ef, dict):
                                pkeys = _resolve_fav_parent_keys(jellyfin, ef, series_keys_by_id)
                                if not pkeys:
                                    watch_missing = True
                                    break
                                fav_keys.update(identity_keys(ef))
                                fav_keys.update(pkeys)
                        if watch_missing:
                            break
                        if hasattr(jellyfin, "user_favorites"):
                            base_favs = jellyfin.user_favorites(uid)
                            if not isinstance(base_favs, list):
                                watch_missing = True
                                break
                            for bf in base_favs:
                                if isinstance(bf, dict):
                                    fav_keys.update(identity_keys(bf))
                if active_humans == 0:
                    watch_missing = True
        if hasattr(jellyfin, "sessions"):
            sessions = jellyfin.sessions()
            if not isinstance(sessions, list):
                streams_missing = True
            else:
                stream_keys, stream_names = expand_stream_keys(sessions, series_keys_by_id, jf_id_keys)

    if watch_missing or streams_missing:
        result["partial_outage"] = True
        result["ok"] = False
        if watch_missing:
            result["errors"].append("jellyfin_watch_or_favorites_unavailable")
        if streams_missing:
            result["errors"].append("jellyfin_sessions_unavailable")

    excluded_global_ms_ids = {
        str(e.get("mediaServerId")).strip()
        for e in existing
        if isinstance(e, dict) and e.get("mediaServerId") and e.get("ruleGroupId") is None
    }
    excluded_global_keys: set[str] = set()
    for ex in existing:
        if isinstance(ex, dict) and ex.get("ruleGroupId") is None:
            excluded_global_keys.update(maintainerr_item_keys(ex, jf_id_keys))

    libs: dict[str, tuple[list[dict[str, Any]], dict[int, str]]] = {}
    for app_name, client, endpoint, mtype in (
        ("radarr", radarr, "/api/v3/movie", 1),
        ("sonarr", sonarr, "/api/v3/series", 2),
    ):
        if not client.configured:
            continue
        items = client.library(endpoint)
        tag_map = client.tags()
        if items is None or tag_map is None:
            result["blocked"] = True
            result["ok"] = False
            result["reason"] = f"{app_name} library/tags unavailable"
            continue
        libs[app_name] = (items, tag_map)

    movie_hist_cache: dict[int, Optional[list[dict[str, Any]]]] = {}
    ep_files_cache: dict[int, Optional[list[dict[str, Any]]]] = {}
    episodes_cache: dict[int, Optional[list[dict[str, Any]]]] = {}
    series_hist_cache: dict[int, Optional[list[dict[str, Any]]]] = {}

    def _movie_import_age_reason(client: Any, movie: dict[str, Any]) -> tuple[str, bool]:
        if min_age_sec <= 0:
            return "", True
        mid = movie.get("id")
        if hasattr(client, "movie_history") and mid is not None:
            m_int = int(mid)
            if m_int not in movie_hist_cache:
                movie_hist_cache[m_int] = client.movie_history(m_int)
            m_hist = movie_hist_cache[m_int]
            if m_hist is None:
                return "", False
            import_dt = movie_initial_import_dt(movie, m_hist)
            if import_dt == FAR_FUTURE:
                return "import_age_unknown", True
            if (cur_now - import_dt).total_seconds() < min_age_sec:
                return "import_age_grace", True
            return "", True
        if movie.get("added"):
            added_dt = parse_iso_date(str(movie["added"]))
            if added_dt != FAR_FUTURE and (cur_now - added_dt).total_seconds() < min_age_sec:
                return "import_age_grace", True
        return "", True

    def _series_import_age_reason(client: Any, series: dict[str, Any], season_num: Optional[int]) -> tuple[str, bool]:
        if min_age_sec <= 0:
            return "", True
        sid = series.get("id")
        if (
            sid is not None
            and hasattr(client, "episode_files")
            and hasattr(client, "episodes")
            and hasattr(client, "series_import_history")
        ):
            s_int = int(sid)
            if s_int not in ep_files_cache:
                ep_files_cache[s_int] = client.episode_files(s_int)
            if s_int not in episodes_cache:
                episodes_cache[s_int] = client.episodes(s_int)
            if s_int not in series_hist_cache:
                series_hist_cache[s_int] = client.series_import_history(s_int)
            efiles = ep_files_cache[s_int]
            eps = episodes_cache[s_int]
            s_hist = series_hist_cache[s_int]
            if not isinstance(efiles, list) or not isinstance(eps, list) or not isinstance(s_hist, list):
                return "", False
            relevant = [ef for ef in efiles if ef.get("seasonNumber") == int(season_num)] if season_num is not None else efiles
            if not relevant:
                return "no_episode_files", True
            import_dt = season_initial_import_dt(relevant, eps, s_hist)
            if import_dt == FAR_FUTURE:
                return "import_age_unknown", True
            if (cur_now - import_dt).total_seconds() < min_age_sec:
                return "import_age_grace", True
            return "", True
        if series.get("added"):
            added_dt = parse_iso_date(str(series["added"]))
            if added_dt != FAR_FUTURE and (cur_now - added_dt).total_seconds() < min_age_sec:
                return "import_age_grace", True
        return "", True

    # 1) Global exclusion enforcement (backwards-compatible with exclusion-only Maintainerr stubs)
    for app_name, client, _endpoint, mtype in (
        ("radarr", radarr, "/api/v3/movie", 1),
        ("sonarr", sonarr, "/api/v3/series", 2),
    ):
        if app_name not in libs:
            continue
        items, tag_map = libs[app_name]
        for item in items:
            if not isinstance(item, dict):
                continue
            labels = {tag_map.get(int(t), "").strip().lower() for t in (item.get("tags") or []) if str(t).isdigit()}
            ik = identity_keys(item)
            reasons: list[str] = []
            if labels & protected_tags:
                reasons.append("protected_tag")
            if ik & fav_keys:
                reasons.append("favorite_protected")
            if min_age_days > 0:
                if app_name == "radarr":
                    age_r, age_ok = _movie_import_age_reason(client, item)
                else:
                    age_r, age_ok = _series_import_age_reason(client, item, None)
                if not age_ok:
                    result["ok"] = False
                    result["errors"].append(f"{app_name}_history_unavailable:{item.get('id')}")
                elif age_r == "import_age_grace":
                    reasons.append(age_r)
                # Note: missing/unimported/unknown import dates are NOT written into permanent
                # global exclusions (that would lock backlog items out forever); they ARE
                # actively removed from deleting collections in step 2 below.
            if app_name == "sonarr" and ep_fav_series_names:
                if normalize_title(str(item.get("title") or "")) in ep_fav_series_names:
                    reasons.append("episode_favorite")
            if not reasons:
                continue
            title = _safe_str(item.get("title") or f"item-{item.get('id')}")
            id_index = jf_movie_ids_by_key if app_name == "radarr" else jf_series_ids_by_key
            direct_ms_id = str(item.get("mediaServerId") or "").strip()
            if direct_ms_id:
                candidate_ids = {direct_ms_id}
            else:
                candidate_ids = {jid for k in ik for jid in id_index.get(k, ())}
            if len(candidate_ids) != 1:
                result["skipped_unresolved"].append(
                    {
                        "service": app_name,
                        "id": item.get("id"),
                        "title": title,
                        "reasons": reasons,
                        "cause": "jellyfin_id_unresolved" if not candidate_ids else "jellyfin_id_ambiguous",
                    }
                )
                continue
            ms_id = next(iter(candidate_ids))
            if ms_id in excluded_global_ms_ids or (ik and (ik & excluded_global_keys)):
                continue
            if zero_rule_groups:
                ms_excl = maintainerr.rule_exclusions(media_server_id=ms_id)
                if not isinstance(ms_excl, list) or not all(isinstance(x, dict) for x in ms_excl):
                    result["ok"] = False
                    result["errors"].append(f"maintainerr_exclusion_check_failed:{app_name}:{ms_id}")
                    continue
                if any(ex.get("ruleGroupId") is None for ex in ms_excl):
                    excluded_global_ms_ids.add(ms_id)
                    continue
            payload = {"mediaId": ms_id, "action": 0}
            prop = {
                "service": app_name,
                "title": title,
                "media_server_id": ms_id,
                "tmdb_id": item.get("tmdbId"),
                "reasons": reasons,
            }
            result["proposals"].append(prop)
            if apply_actions:
                if maintainerr.add_exclusion(payload):
                    excluded_global_ms_ids.add(ms_id)
                    result["applied"].append(prop)
                else:
                    result["ok"] = False
                    result["errors"].append(f"maintainerr_exclude_failed:{app_name}:{ms_id}")

    # 2) Active deleting collection guard (remove too-young / favorited / tagged / streaming / unchecked items)
    if collections is not None and not result["blocked"]:
        rad_movies, rad_tags = libs.get("radarr", ([], {}))
        son_series, son_tags = libs.get("sonarr", ([], {}))
        movie_by_tmdb: dict[str, dict[str, Any]] = {}
        movie_by_key: dict[str, dict[str, Any]] = {}
        for m in rad_movies:
            if not isinstance(m, dict):
                continue
            if m.get("tmdbId"):
                movie_by_tmdb[str(m["tmdbId"]).strip().lower()] = m
            for k in identity_keys(m):
                movie_by_key[k] = m
        series_by_tvdb: dict[str, dict[str, Any]] = {}
        series_by_tmdb: dict[str, dict[str, Any]] = {}
        series_by_key: dict[str, dict[str, Any]] = {}
        for s in son_series:
            if not isinstance(s, dict):
                continue
            if s.get("tvdbId"):
                series_by_tvdb[str(s["tvdbId"]).strip().lower()] = s
            if s.get("tmdbId"):
                series_by_tmdb[str(s["tmdbId"]).strip().lower()] = s
            for k in identity_keys(s):
                series_by_key[k] = s

        for col in collections:
            if not isinstance(col, dict) or col.get("id") is None:
                continue
            if not (col.get("isActive") and col.get("arrAction") in MAINTAINERR_DELETING_ACTIONS):
                continue
            cid = int(col["id"])
            detailed = maintainerr.all_collection_media(cid)
            if not isinstance(detailed, list):
                result["ok"] = False
                result["errors"].append(f"maintainerr_collection_unavailable:{cid}")
                continue
            col_items = detailed if detailed else (col.get("media") or [])
            col_type = str(col.get("type") or "").lower()

            for item in col_items:
                if not isinstance(item, dict):
                    continue
                ms_id = item.get("mediaServerId")
                if not ms_id:
                    continue
                mdata = item.get("mediaData") if isinstance(item.get("mediaData"), dict) else {}
                item_keys = maintainerr_item_keys(item, jf_id_keys)
                title = str(mdata.get("title") or ms_id)
                remove_reason = ""
                if item_keys & fav_keys:
                    remove_reason = "favorite_protected"
                elif (item_keys & stream_keys) or (normalize_title(title) in stream_names):
                    remove_reason = "active_playback"
                elif col_type == "movie" or str(mdata.get("type") or "").lower() == "movie":
                    tmdb = str(item.get("tmdbId") or _extract_provider_id(mdata.get("providerIds"), "tmdb")).strip().lower()
                    movie = movie_by_tmdb.get(tmdb) or next((movie_by_key[k] for k in item_keys if k in movie_by_key), None)
                    if movie and movie.get("id") is not None:
                        title = str(movie.get("title") or title)
                        m_keys = identity_keys(movie)
                        m_labels = {rad_tags.get(int(t), "").strip().lower() for t in (movie.get("tags") or []) if str(t).isdigit()}
                        if m_labels & protected_tags:
                            remove_reason = "protected_tag"
                        elif m_keys & fav_keys:
                            remove_reason = "favorite_protected"
                        elif (m_keys & stream_keys) or (normalize_title(title) in stream_names):
                            remove_reason = "active_playback"
                        elif not movie.get("hasFile"):
                            remove_reason = "missing_video_file"
                        else:
                            age_r, age_ok = _movie_import_age_reason(radarr, movie)
                            if not age_ok:
                                result["ok"] = False
                                result["errors"].append(f"radarr_history_unavailable:{movie['id']}")
                                continue
                            if age_r:
                                remove_reason = age_r
                else:
                    parent_item = mdata.get("parentItem") if isinstance(mdata.get("parentItem"), dict) else {}
                    tvdb = str(
                        item.get("tvdbId")
                        or _extract_provider_id(parent_item.get("providerIds"), "tvdb")
                        or _extract_provider_id(mdata.get("providerIds"), "tvdb")
                    ).strip().lower()
                    tmdb = str(
                        item.get("tmdbId")
                        or _extract_provider_id(parent_item.get("providerIds"), "tmdb")
                        or _extract_provider_id(mdata.get("providerIds"), "tmdb")
                    ).strip().lower()
                    series = (
                        series_by_tvdb.get(tvdb)
                        or series_by_tmdb.get(tmdb)
                        or next((series_by_key[k] for k in item_keys if k in series_by_key), None)
                    )
                    if series and series.get("id") is not None:
                        s_title = str(series.get("title") or title)
                        season_num = mdata.get("index")
                        s_num_int = int(season_num) if season_num is not None and str(season_num).lstrip("-").isdigit() else None
                        title = f"{s_title} S{s_num_int:02d}" if s_num_int is not None else s_title
                        all_s_keys = identity_keys(series)
                        if s_num_int is not None:
                            all_s_keys.update(season_identity_keys(series, s_num_int))
                        s_labels = {son_tags.get(int(t), "").strip().lower() for t in (series.get("tags") or []) if str(t).isdigit()}
                        if s_labels & protected_tags:
                            remove_reason = "protected_tag"
                        elif (all_s_keys & fav_keys) or (normalize_title(s_title) in ep_fav_series_names):
                            remove_reason = "favorite_protected"
                        elif (all_s_keys & stream_keys) or (normalize_title(s_title) in stream_names):
                            remove_reason = "active_playback"
                        else:
                            age_r, age_ok = _series_import_age_reason(sonarr, series, s_num_int)
                            if not age_ok:
                                result["ok"] = False
                                result["errors"].append(f"sonarr_history_unavailable:{series['id']}")
                                continue
                            if age_r:
                                remove_reason = age_r

                if not remove_reason and (watch_missing or streams_missing):
                    remove_reason = "jellyfin_partial_outage"
                if not remove_reason:
                    continue
                entry = {
                    "action": "remove_from_collection",
                    "collection_id": cid,
                    "media_server_id": str(ms_id),
                    "title": _safe_str(title),
                    "reason": remove_reason,
                }
                result["collection_removals"].append(entry)
                result["proposals"].append(entry)
                if apply_actions:
                    if maintainerr.remove_from_collection(cid, ms_id):
                        result["applied"].append(entry)
                    else:
                        result["ok"] = False
                        result["errors"].append(f"maintainerr_remove_failed:{cid}:{ms_id}")
    return result


def _canonical_plan_hash(plan_entries: list[dict[str, Any]]) -> str:
    canonical = json.dumps(
        {"kind": "media_deletion_plan_v1", "entries": sorted(plan_entries, key=lambda x: (str(x.get("service")), str(x.get("id"))))},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _matches_any_title(candidate: str, titles: set[str]) -> bool:
    norm_cand = normalize_title(candidate)
    if not norm_cand:
        return False
    for raw in titles:
        if not raw:
            continue
        if normalize_title(raw) == norm_cand:
            return True
        if matches_title(raw, candidate):
            return True
    return False


def _path_within_dir(target: Path, base_resolved: Path) -> bool:
    try:
        resolved = target.resolve()
        return resolved == base_resolved or base_resolved in resolved.parents
    except OSError:
        return False


def run_deletion_sync_task(
    *,
    radarr: Any,
    sonarr: Any,
    protected_tags: frozenset[str],
    mount_ok: bool,
    retention_delete_enabled: bool,
    apply_actions: bool,
    seerr: Any = None,
    seerr_requests: Optional[list[dict[str, Any]]] = None,
    sync_seerr_requests: bool = False,
    jellyfin_sessions: Optional[list[dict[str, Any]]] = None,
    require_sessions: bool = False,
    favorite_keys: Optional[set[str]] = None,
    require_favorites: bool = False,
    active_terms: Optional[set[str]] = None,
    active_queue_keys: Optional[set[str]] = None,
    require_active_terms: bool = False,
    media_dir: str = "",
    guard: Any = None,
    max_deletions: int = 3,
    confirm_hash: str = "",
    require_confirm_hash: bool = False,
    confirm_expires_at: float = 0.0,
    plan_seen: Optional[dict[str, float]] = None,
    plan_max_age_sec: float = 3600.0,
    reverify_before_delete: bool = True,
    recovery_log: Optional[list[dict[str, Any]]] = None,
    persist_recovery_fn: Optional[Callable[[list[dict[str, Any]]], bool]] = None,
    missing_tracker: Optional[MissingItemTracker] = None,
    predelete_verify_fn: Optional[Callable[[], tuple[bool, set[str], set[str], set[str]]]] = None,
    now: float = 0.0,
) -> dict[str, Any]:
    """Identify missing-file library entries with optional Seerr request reconciliation.

    Note: removes ARR library entries (`deleteFiles=false`) and optional matching Seerr
    requests only. `recovery_log` stores metadata & request IDs for manual re-adding;
    it is NOT a media-file backup or quarantine.
    """
    can_delete = bool(apply_actions and mount_ok and retention_delete_enabled)
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not can_delete,
        "recovery_scope": "metadata_and_requests_only",
        "plan_sha256": "",
        "proposals": [],
        "applied": [],
        "request_proposals": [],
        "request_applied": [],
        "failed_items": [],
        "failed_requests": [],
        "errors": [],
        "partial_failure": False,
        "skipped_protected": 0,
        "blocked": False,
    }
    if not mount_ok:
        result.update({"ok": False, "blocked": True, "reason": "mount_guard failed", "dry_run": True})
        return result
    if apply_actions and not retention_delete_enabled:
        result.update({"ok": False, "blocked": True, "reason": "MEDIA_SYNC_RETENTION_DELETE_ENABLED is false", "dry_run": True})
    if require_sessions and not isinstance(jellyfin_sessions, list):
        result.update({"ok": False, "blocked": True, "reason": "jellyfin sessions unavailable (fail-closed)", "dry_run": True})
        return result
    if require_favorites and not isinstance(favorite_keys, set):
        result.update({"ok": False, "blocked": True, "reason": "jellyfin favorites unavailable (fail-closed)", "dry_run": True})
        return result
    if require_active_terms and not isinstance(active_terms, set):
        result.update({"ok": False, "blocked": True, "reason": "active download terms unavailable (fail-closed)", "dry_run": True})
        return result

    media_base: Optional[Path] = None
    if media_dir:
        mb = Path(media_dir)
        if not mb.is_dir() or mb.is_symlink():
            result.update({"ok": False, "blocked": True, "reason": "media_dir missing or symlink", "dry_run": True})
            return result
        media_base = mb.resolve()

    active_keys: set[str] = set()
    if isinstance(jellyfin_sessions, list):
        for sess in jellyfin_sessions:
            if isinstance(sess, dict) and isinstance(sess.get("NowPlayingItem"), dict):
                active_keys.update(identity_keys(sess["NowPlayingItem"]))
    fav_keys = set(favorite_keys or set())
    dl_terms = set(active_terms or set())
    active_q_keys = set(active_queue_keys or set())

    pending_targets: list[tuple[str, Any, str, dict[str, Any], str, str]] = []
    title_counts: dict[tuple[str, str], int] = {}
    cached_libs: dict[str, tuple[list[dict[str, Any]], dict[int, str]]] = {}

    for app_name, client, endpoint in (
        ("radarr", radarr, "/api/v3/movie"),
        ("sonarr", sonarr, "/api/v3/series"),
    ):
        if not client.configured:
            continue
        items = client.library(endpoint)
        tag_map = client.tags()
        if items is None or tag_map is None:
            result.update({"ok": False, "blocked": True, "reason": f"{app_name} library/tags unavailable", "dry_run": True})
            continue
        cached_libs[app_name] = (items, tag_map)
        for item in items:
            if isinstance(item, dict) and item.get("title"):
                nt = normalize_title(str(item["title"]))
                if nt:
                    title_counts[(app_name, nt)] = title_counts.get((app_name, nt), 0) + 1

    if result["blocked"] and any(app_name not in cached_libs for app_name, c in (("radarr", radarr), ("sonarr", sonarr)) if c.configured):
        return result

    ts = now if now > 0 else time.time()
    for app_name, client, endpoint in (
        ("radarr", radarr, "/api/v3/movie"),
        ("sonarr", sonarr, "/api/v3/series"),
    ):
        if app_name not in cached_libs:
            continue
        items, tag_map = cached_libs[app_name]
        target_url = sanitize_text(str(getattr(client, "base_url", "") or ""))
        for item in items:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            mkey = f"{app_name}:{item['id']}"
            labels = {tag_map.get(int(t), "").strip().lower() for t in (item.get("tags") or []) if str(t).isdigit()}
            if labels & protected_tags or bool(item.get("isFavorite", False)):
                result["skipped_protected"] += 1
                if missing_tracker is not None:
                    missing_tracker.observe(mkey, present=True, now=ts)
                continue
            ik = identity_keys(item)
            if (active_keys and (ik & active_keys)) or (fav_keys and (ik & fav_keys)):
                result["skipped_protected"] += 1
                if missing_tracker is not None:
                    missing_tracker.observe(mkey, present=True, now=ts)
                continue
            title_raw = str(item.get("title") or "").strip()
            nt = normalize_title(title_raw)
            if not title_raw or not nt or title_counts.get((app_name, nt), 0) > 1:
                result["skipped_protected"] += 1
                continue
            q_key = f"arr_queue:{app_name}:{item['id']}"
            if (active_q_keys and q_key in active_q_keys) or (dl_terms and _matches_any_title(title_raw, dl_terms)):
                result["skipped_protected"] += 1
                if missing_tracker is not None:
                    missing_tracker.observe(mkey, present=True, now=ts)
                continue
            path = str(item.get("path") or "").strip()
            has_file = bool(item.get("hasFile", False)) if app_name == "radarr" else int((item.get("statistics") or {}).get("episodeFileCount", 0) or 0) > 0
            if not has_file or not path:
                if missing_tracker is not None:
                    missing_tracker.observe(mkey, present=True, now=ts)
                continue
            item_path = Path(path)
            if item_path.is_symlink():
                result["skipped_protected"] += 1
                continue
            if media_base is not None and not _path_within_dir(item_path, media_base):
                result["skipped_protected"] += 1
                continue
            # Fail-closed on OSError: path_exists_safe returns True on stale/unreadable mount
            if path_exists_safe(path):
                if missing_tracker is not None:
                    missing_tracker.observe(mkey, present=True, now=ts)
                continue
            if missing_tracker is not None:
                obs = missing_tracker.observe(mkey, present=False, now=ts)
                if obs != "propose_remove":
                    result.setdefault("debouncing", []).append({"service": app_name, "id": item["id"], "status": obs})
                    continue
            title = _safe_str(title_raw)
            del_ep = f"{endpoint}/{item['id']}?deleteFiles=false&addImportListExclusion=false"
            prop = {
                "service": app_name,
                "target_url": target_url,
                "id": item["id"],
                "title": title,
                "path": sanitize_text(path),
                "tmdbId": item.get("tmdbId"),
                "tvdbId": item.get("tvdbId"),
                "action": del_ep,
                "reason": "missing_on_disk",
            }
            result["proposals"].append(prop)
            pending_targets.append((app_name, client, endpoint, item, title, del_ep))

    # Optional Seerr request reconciliation (strict type, non-contradicting stable IDs, valid seasons)
    matched_requests: list[tuple[int | str, str]] = []
    seen_req_ids: set[str] = set()
    if sync_seerr_requests and seerr is not None and getattr(seerr, "configured", False):
        if not isinstance(seerr_requests, list) or not all(isinstance(r, dict) for r in seerr_requests):
            result.update({"ok": False, "blocked": True, "reason": "seerr requests unavailable (fail-closed)", "dry_run": True})
        else:
            conflict_found = False
            for req in seerr_requests:
                rid_norm = parse_positive_id_str(req.get("id"))
                if rid_norm and rid_norm in seen_req_ids:
                    continue
                matched = False
                for app, _c, _e, it, _t, _d in pending_targets:
                    exp_type = "movie" if app == "radarr" else "tv"
                    m_status = match_seerr_request_identity(
                        req,
                        expected_type=exp_type,
                        target_tmdb=it.get("tmdbId"),
                        target_tvdb=it.get("tvdbId") if exp_type == "tv" else None,
                    )
                    if m_status in ("conflict", "invalid"):
                        conflict_found = True
                        break
                    if m_status == "match":
                        if exp_type == "tv" and extract_seerr_request_seasons(req) is None:
                            continue
                        matched = True
                if conflict_found:
                    matched_requests.clear()
                    result["request_proposals"].clear()
                    result.update({"ok": False, "blocked": True, "reason": "seerr_id_conflict", "dry_run": True})
                    break
                if matched:
                    rid = req["id"]
                    seen_req_ids.add(rid_norm)
                    reason = "matching_missing_library_item"
                    result["request_proposals"].append({"service": "seerr", "request_id": rid, "reason": reason})
                    matched_requests.append((rid, reason))

    # Bind plan_sha256 to exact targets, paths, IDs, actions, and matched request IDs
    hash_entries = [
        {**prop, "matched_request_ids": sorted(str(r) for r, _ in matched_requests)}
        for prop in result["proposals"]
    ]
    result["plan_sha256"] = _canonical_plan_hash(hash_entries) if hash_entries else ""
    if plan_seen is not None and result["plan_sha256"] and ts > 0:
        plan_seen.setdefault(result["plan_sha256"], ts)
        if len(plan_seen) > 50:
            for k, _ in sorted(plan_seen.items(), key=lambda kv: kv[1])[:-50]:
                plan_seen.pop(k, None)

    if len(pending_targets) > max(1, int(max_deletions)):
        result.update(
            {
                "ok": False,
                "blocked": True,
                "dry_run": True,
                "reason": f"max_deletions_exceeded:{len(pending_targets)}>{max_deletions}",
            }
        )
        return result

    if can_delete and pending_targets and (require_confirm_hash or confirm_hash):
        clean_hash = (confirm_hash or "").strip().lower()
        if not result["plan_sha256"] or clean_hash != result["plan_sha256"].lower():
            result.update({"ok": False, "blocked": True, "dry_run": True, "reason": "confirm_hash_mismatch"})
            return result
        if confirm_expires_at > 0 and ts > confirm_expires_at:
            result.update({"ok": False, "blocked": True, "dry_run": True, "reason": "plan_expired"})
            return result
        if plan_seen is not None and plan_max_age_sec > 0 and ts > 0:
            first_seen = float(plan_seen.get(result["plan_sha256"], ts))
            if (ts - first_seen) > plan_max_age_sec:
                result.update({"ok": False, "blocked": True, "dry_run": True, "reason": "plan_expired"})
                return result

    if not can_delete or result["blocked"]:
        return result

    deleted_any = False
    for app_name, client, endpoint, item, title, del_ep in pending_targets:
        # Re-verify mount integrity, path absence, and live item state right before deletion
        if guard is not None:
            g_ok, _g_errs = guard.verify_integrity()
            if not g_ok:
                result["errors"].append(f"predelete_mount_failed:{app_name}:{item.get('id')}")
                result["blocked"] = True
                result["ok"] = False
                break
            if hasattr(guard, "jit_write_probe"):
                j_ok, _j_errs = guard.jit_write_probe()
                if not j_ok:
                    result["errors"].append(f"predelete_jit_probe_failed:{app_name}:{item.get('id')}")
                    result["blocked"] = True
                    result["ok"] = False
                    break
        raw_path = str(item.get("path") or "")
        if path_exists_safe(raw_path) or folder_has_videos(raw_path):
            result["errors"].append(f"path_reappeared_before_delete:{app_name}:{item.get('id')}")
            result["failed_items"].append({"service": app_name, "id": item.get("id")})
            result["ok"] = False
            continue
        if predelete_verify_fn is not None:
            pv_ok, pv_active, pv_favs, pv_terms = predelete_verify_fn()
            if not pv_ok:
                result["errors"].append(f"predelete_protection_unavailable:{app_name}:{item.get('id')}")
                result["blocked"] = True
                result["ok"] = False
                break
            ik_item = identity_keys(item)
            q_key = f"arr_queue:{app_name}:{item.get('id')}"
            if (pv_active and ((ik_item & pv_active) or q_key in pv_active)) or (pv_favs and (ik_item & pv_favs)) or (pv_terms and _matches_any_title(str(item.get("title") or title), pv_terms)):
                result["errors"].append(f"item_protected_before_delete:{app_name}:{item.get('id')}")
                result["failed_items"].append({"service": app_name, "id": item.get("id")})
                result["ok"] = False
                continue
        if reverify_before_delete:
            live_items = client.library(endpoint)
            live_tags = client.tags()
            if live_items is None or live_tags is None:
                result["errors"].append(f"predelete_api_unavailable:{app_name}:{item.get('id')}")
                result["blocked"] = True
                result["ok"] = False
                break
            match = next((x for x in live_items if isinstance(x, dict) and x.get("id") == item.get("id")), None)
            if match is None:
                result["errors"].append(f"item_disappeared_before_delete:{app_name}:{item.get('id')}")
                result["ok"] = False
                continue
            live_labels = {live_tags.get(int(t), "").strip().lower() for t in (match.get("tags") or []) if str(t).isdigit()}
            match_path = str(match.get("path") or "")
            if (live_labels & protected_tags) or match_path != raw_path or folder_has_videos(match_path):
                result["errors"].append(f"item_drifted_before_delete:{app_name}:{item.get('id')}")
                result["failed_items"].append({"service": app_name, "id": item.get("id")})
                result["ok"] = False
                continue

        rec_entry = {
            "timestamp": ts,
            "scope": "metadata_only",
            "service": app_name,
            "id": item.get("id"),
            "title": title,
            "path": sanitize_text(str(item.get("path") or "")),
            "tmdbId": item.get("tmdbId"),
            "tvdbId": item.get("tvdbId"),
            "imdbId": item.get("imdbId"),
            "qualityProfileId": item.get("qualityProfileId"),
            "rootFolderPath": sanitize_text(str(item.get("rootFolderPath") or "")),
            "reason": "missing_on_disk",
        }
        if recovery_log is not None:
            recovery_log.append(rec_entry)
            if len(recovery_log) > MAX_RECOVERY_RECORDS:
                del recovery_log[:-MAX_RECOVERY_RECORDS]
        if persist_recovery_fn is not None:
            try:
                saved_ok = bool(persist_recovery_fn(recovery_log if recovery_log is not None else [rec_entry]))
            except Exception:
                saved_ok = False
            if not saved_ok:
                if recovery_log is not None and recovery_log and recovery_log[-1] is rec_entry:
                    recovery_log.pop()
                result["errors"].append(f"recovery_persist_failed:{app_name}:{item.get('id')}")
                result["blocked"] = True
                result["ok"] = False
                break

        if client.delete_item(del_ep):
            deleted_any = True
            result["applied"].append({"service": app_name, "id": item["id"], "title": title})
        else:
            result["failed_items"].append({"service": app_name, "id": item.get("id")})
            result["errors"].append(f"delete_failed:{app_name}:{item.get('id')}")
            result["ok"] = False

    if deleted_any and matched_requests and seerr is not None and hasattr(seerr, "delete_request"):
        for rid, _reason in matched_requests:
            if seerr.delete_request(rid):
                result["request_applied"].append({"service": "seerr", "request_id": rid})
            else:
                result["failed_requests"].append({"service": "seerr", "request_id": rid})
                result["errors"].append(f"seerr_delete_failed:{rid}")
                result["ok"] = False

    if result["errors"] and (result["applied"] or result["request_applied"]):
        result["partial_failure"] = True
    return result


def run_request_healing_task(
    *,
    seerr: Any,
    requests: Optional[list[dict[str, Any]]],
    breaker: RetryCircuitBreaker,
    now: float,
    apply_actions: bool,
    show_requester: bool = False,
    ancient_sec: float = 3 * 86400.0,
    retry_cooldown_sec: float = 60.0,
    requests_complete: bool = False,
    defer_alert_mark: bool = False,
) -> dict[str, Any]:
    """Propose or apply retries on failed Seerr requests within retry budget."""
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "lockout_alerts": [],
        "errors": [],
        "blocked": False,
    }
    if requests is None:
        result["ok"] = False
        result["blocked"] = True
        result["reason"] = "seerr requests unavailable"
        return result

    cur_dt = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
    active_failed_keys: set[str] = set()

    for req in requests:
        if not isinstance(req, dict):
            continue
        raw_status = req.get("status")
        if isinstance(raw_status, bool) or raw_status is None:
            continue
        try:
            req_status = int(raw_status)
        except (TypeError, ValueError):
            continue
        # Seerr status 4 = FAILED
        if req_status != 4:
            continue
        rid = _safe_int_id(req.get("id"))
        if rid is None:
            continue
        key = f"seerr_retry:{rid}"
        active_failed_keys.add(key)

        created_raw = str(req.get("createdAt") or "").strip()
        is_ancient = False
        if ancient_sec > 0 and created_raw:
            created_dt = parse_iso_date(created_raw)
            if created_dt != FAR_FUTURE and (cur_dt - created_dt).total_seconds() > ancient_sec:
                is_ancient = True

        allowed, reason = breaker.should_attempt(key, now=now, cooldown_sec=retry_cooldown_sec)
        if not allowed:
            if reason == "locked_out" and not is_ancient and breaker.can_emit_lockout_alert(key, now=now):
                entry = breaker.export().get(key) or {}
                by = req.get("requestedBy") if isinstance(req.get("requestedBy"), dict) else {}
                req_name = _safe_str(by.get("displayName") or by.get("username") or "") if show_requester else ""
                result["lockout_alerts"].append(
                    {
                        "service": "seerr",
                        "request_id": rid,
                        "breaker_keys": [key],
                        "media_type": _safe_str(req.get("type") or "media"),
                        "retries": int(entry.get("retries") or breaker.max_retries),
                        "requester_name": req_name,
                    }
                )
                if not defer_alert_mark:
                    breaker.mark_lockout_alert_sent(key)
            continue
        if is_ancient:
            continue
        result["proposals"].append({"service": "seerr", "request_id": rid, "action": "retry"})
        if apply_actions:
            if hasattr(seerr, "retry_request_result"):
                resp = seerr.retry_request_result(rid)
                ok = resp is not None
                raw_resp_status = resp.get("status") if isinstance(resp, dict) else None
                recovered = (
                    not isinstance(raw_resp_status, bool)
                    and raw_resp_status in (2, 3, 5)
                )
            else:
                ok = bool(seerr.retry_request(rid))
                recovered = False
            if recovered:
                breaker.record_success(key)
            else:
                breaker.record_failure(key, now=now)
            if ok:
                result["applied"].append({"service": "seerr", "request_id": rid, "action": "retry", "recovered": recovered})
            else:
                result["ok"] = False
                result["errors"].append(f"seerr:retry_failed:{rid}")

    if requests_complete:
        for key in list(breaker.export()):
            if key.startswith("seerr_retry:") and key not in active_failed_keys:
                breaker.record_success(key)
    return result


def _has_descendant_integrity_marker(root: Path) -> bool:
    """Return True if any non-symlink descendant inside root holds INTEGRITY_BLOCKED_MARKER (fail-closed)."""
    saw_error = False

    def _on_err(_exc: OSError) -> None:
        nonlocal saw_error
        saw_error = True

    try:
        for _dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_on_err):
            if INTEGRITY_BLOCKED_MARKER in filenames or INTEGRITY_BLOCKED_MARKER in dirnames:
                return True
            if saw_error:
                return True
    except OSError:
        return True
    return saw_error


def _stat_cleanup_candidate(entry: Path, base_resolved: Path, base_dev: int) -> Optional[tuple[Path, os.stat_result, bool]]:
    """Return (resolved, lstat, is_dir) for a safe directory or TEMP_CLEANUP_PREFIXES regular file."""
    st = os.lstat(entry)
    if stat.S_ISLNK(st.st_mode):
        return None
    is_dir = stat.S_ISDIR(st.st_mode)
    is_temp_file = stat.S_ISREG(st.st_mode) and entry.name.startswith(TEMP_CLEANUP_PREFIXES)
    if not is_dir and not is_temp_file:
        return None
    if st.st_dev != base_dev:
        return None
    resolved = entry.resolve()
    if base_resolved not in resolved.parents:
        return None
    return resolved, st, is_dir


def _check_cleanup_guard(guard: Any, label: str, result: dict[str, Any]) -> bool:
    """Run read-only mount check and JIT write+fsync probe (when supported) right before a destructive action."""
    if guard is None:
        return True
    g_ok, _g_errs = guard.verify_integrity()
    if not g_ok:
        result["errors"].append(f"jit_mount_failed:{label}")
        result["blocked"] = True
        result["ok"] = False
        return False
    if hasattr(guard, "jit_write_probe"):
        j_ok, _j_errs = guard.jit_write_probe()
        if not j_ok:
            result["errors"].append(f"jit_write_probe_failed:{label}")
            result["blocked"] = True
            result["ok"] = False
            return False
    return True


ZOMBIE_ELIGIBLE_SAB_STATUSES: frozenset[str] = frozenset({"queued", "paused"})


def _parse_sab_zombie_slot(slot: dict[str, Any]) -> Optional[tuple[str, str, str, str]]:
    """Extract strictly typed (nzo_id, filename, status_lower, storage) or None if malformed."""
    raw_nzo = slot.get("nzo_id")
    raw_fn = slot.get("filename")
    raw_st = slot.get("status")
    raw_storage = slot.get("storage")
    if not isinstance(raw_nzo, str) or not isinstance(raw_fn, str) or not isinstance(raw_st, str):
        return None
    if raw_storage is not None and not isinstance(raw_storage, str):
        return None
    nzo = raw_nzo.strip()
    filename = raw_fn.strip()
    status = raw_st.strip().lower()
    storage_path = raw_storage.strip() if isinstance(raw_storage, str) else ""
    if not nzo or not filename or not status:
        return None
    return nzo, filename, status, storage_path


def _delete_zombie_sab_slots(
    *,
    sab: Any,
    sab_slots: Optional[list[dict[str, Any]]],
    library_movies: Optional[list[dict[str, Any]]],
    library_series: Optional[list[dict[str, Any]]],
    active_download_ids: Optional[set[str]],
    seen_obfuscated_zombies: Optional[set[str]],
    apply_actions: bool,
    result: dict[str, Any],
    active_titles: Optional[set[str]] = None,
    guard: Any = None,
    refresh_zombie_context_fn: Optional[
        Callable[[], tuple[Optional[list[dict[str, Any]]], Optional[set[str]], Optional[set[str]]]]
    ] = None,
    global_queue_paused: bool = False,
) -> bool:
    """Fail-closed read-only diagnostic for unlinked idle SAB queue slots (NEVER deletes queue items).

    SABnzbd's read-only ``mode=queue`` API exposes no authoritative per-slot provenance field.
    Missing ``*arr`` IDs, missing library/queue title matches, obfuscated names, age/grace,
    category names, and ``queued``/``paused`` status alone are NOT proof that a slot is orphaned
    (they cannot reliably distinguish a manually added or globally paused job from a zombie).
    Therefore unlinked idle slots are always retained and reported only as deduplicated diagnostic
    entries in ``result["unmatched_alerts"]``; ``seen_obfuscated_zombies``, ``guard``, and
    ``refresh_zombie_context_fn`` are kept solely for API compatibility and never authorize deletion.
    """
    _ = (seen_obfuscated_zombies, apply_actions, guard, refresh_zombie_context_fn)
    if not getattr(sab, "configured", False) or sab_slots is None:
        return True
    if not isinstance(sab_slots, list) or any(not isinstance(s, dict) for s in sab_slots):
        return True
    if not isinstance(library_movies, list) or not isinstance(library_series, list) or active_download_ids is None:
        return True
    valid_titles: set[str] = set()
    for item in [*library_movies, *library_series]:
        if isinstance(item, dict):
            valid_titles.update(series_aliases(item))
    active_ids_norm = {str(x).strip().lower() for x in active_download_ids if str(x or "").strip()}
    nzo_counts: dict[str, int] = {}
    for s in sab_slots:
        raw_nzo = s.get("nzo_id")
        if isinstance(raw_nzo, str) and raw_nzo.strip():
            key = raw_nzo.strip().lower()
            nzo_counts[key] = nzo_counts.get(key, 0) + 1

    alerted_nzos: set[str] = set()
    for slot in sab_slots:
        parsed = _parse_sab_zombie_slot(slot)
        if parsed is None:
            continue
        nzo, filename, status, storage_path = parsed
        if nzo_counts.get(nzo.lower(), 0) != 1:
            continue
        if (
            nzo.lower() in active_ids_norm
            or status not in ZOMBIE_ELIGIBLE_SAB_STATUSES
            or is_sab_processing_status(status)
        ):
            continue
        if storage_path and _is_integrity_blocked(storage_path):
            continue
        if any(matches_title(t, filename) for t in valid_titles):
            continue
        if active_titles and _matches_any_title(filename, active_titles):
            continue
        if nzo.lower() in alerted_nzos:
            continue
        alerted_nzos.add(nzo.lower())
        result["unmatched_alerts"].append(
            {
                "kind": "sab_unlinked_slot",
                "nzo_id": nzo,
                "path": sanitize_text(filename),
                "status": status,
                "global_paused": bool(global_queue_paused),
                "reason": "global_queue_paused" if global_queue_paused else "provenance_unavailable",
                "action": "retained_manual_check",
            }
        )
    return True


def run_usenet_cleanup_task(
    *,
    downloads_dir: str,
    active_titles: Optional[set[str]],
    mount_ok: bool,
    max_age_hours: float,
    now: float,
    apply_actions: bool,
    incomplete_dir: str = "",
    incomplete_max_age_hours: float = 24.0,
    active_paths: Optional[set[str]] = None,
    guard: Any = None,
    tiered_ages: bool = False,
    library_movies: Optional[list[dict[str, Any]]] = None,
    library_series: Optional[list[dict[str, Any]]] = None,
    episodes_loader: Optional[Callable[[Any], Optional[list[dict[str, Any]]]]] = None,
    sab: Any = None,
    sab_slots: Optional[list[dict[str, Any]]] = None,
    active_download_ids: Optional[set[str]] = None,
    zombie_active_titles: Optional[set[str]] = None,
    seen_obfuscated_zombies: Optional[set[str]] = None,
    cleanup_zombie_slots: bool = False,
    refresh_active_refs_fn: Optional[Callable[[], tuple[Optional[set[str]], Optional[set[str]]]]] = None,
    refresh_zombie_context_fn: Optional[
        Callable[[], tuple[Optional[list[dict[str, Any]]], Optional[set[str]], Optional[set[str]]]]
    ] = None,
    global_queue_paused: bool = False,
) -> dict[str, Any]:
    """Find stale orphaned completed/incomplete folders, prefixed temp files, and zombie SAB slots; fail-closed."""
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "unmatched_alerts": [],
        "errors": [],
        "partial_failure": False,
        "blocked": False,
    }
    if not mount_ok:
        result.update({"ok": False, "blocked": True, "reason": "mount_guard failed"})
        return result
    if not downloads_dir and not incomplete_dir:
        result.update({"ok": False, "blocked": True, "reason": "MEDIA_SYNC_DOWNLOADS_DIR not set"})
        return result
    if active_titles is None:
        result.update({"ok": False, "blocked": True, "reason": "active queue unavailable (fail-closed)"})
        return result

    targets: list[tuple[str, str, float]] = []
    if downloads_dir:
        targets.append(("complete", downloads_dir, max_age_hours))
    if incomplete_dir:
        targets.append(("incomplete", incomplete_dir, incomplete_max_age_hours))

    # Validate all configured directories fail-closed before deleting anything (including zombie slots)
    validated: list[tuple[str, Path, int, int, float]] = []
    for kind, raw_dir, age_hours in targets:
        base = Path(raw_dir)
        try:
            lst = os.lstat(base)
        except OSError:
            result.update({"ok": False, "blocked": True, "reason": f"{kind}_dir missing or symlink"})
            return result
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            result.update({"ok": False, "blocked": True, "reason": f"{kind}_dir missing or symlink"})
            return result
        try:
            base_resolved = base.resolve()
            base_st = os.lstat(base_resolved)
            if not stat.S_ISDIR(base_st.st_mode):
                result.update({"ok": False, "blocked": True, "reason": f"{kind}_dir unreadable"})
                return result
        except OSError:
            result.update({"ok": False, "blocked": True, "reason": f"{kind}_dir unreadable"})
            return result
        validated.append((kind, base_resolved, int(base_st.st_dev), int(base_st.st_ino), max(1.0, float(age_hours)) * 3600.0))

    if cleanup_zombie_slots and sab is not None:
        if not _delete_zombie_sab_slots(
            sab=sab,
            sab_slots=sab_slots,
            library_movies=library_movies,
            library_series=library_series,
            active_download_ids=active_download_ids,
            seen_obfuscated_zombies=seen_obfuscated_zombies,
            apply_actions=apply_actions,
            result=result,
            active_titles=active_titles if zombie_active_titles is None else zombie_active_titles,
            guard=guard,
            refresh_zombie_context_fn=refresh_zombie_context_fn,
            global_queue_paused=global_queue_paused,
        ):
            if result["errors"] and result["applied"]:
                result["partial_failure"] = True
            return result

    episodes_cache: dict[Any, Optional[list[dict[str, Any]]]] = {}
    reported_ep_errors: set[Any] = set()

    def _classify_complete_reason(entry: Path, resolved: Path, age: float, default_age_sec: float, category: str) -> Optional[tuple[str, float]]:
        if not tiered_ages:
            return ("orphan_timeout", default_age_sec) if age >= default_age_sec else None
        if entry.name.startswith(TEMP_CLEANUP_PREFIXES):
            req = min(default_age_sec, 2 * 3600.0)
            return ("temp_prefix", req) if age >= req else None
        if not folder_has_videos(str(resolved)):
            req = min(default_age_sec, 24 * 3600.0)
            return ("no_video_files", req) if age >= req else None
        dup_req = min(default_age_sec, 6 * 3600.0)
        if RE_NUMERIC_DUP_SUFFIX.search(entry.name) and age >= dup_req:
            return ("numeric_dup_suffix", dup_req)
        in_library = False
        imp_req = min(default_age_sec, 24 * 3600.0)
        if age >= imp_req:
            if category == "movies" and library_movies:
                in_library = any(_movie_folder_matches_imported(m, entry.name) for m in library_movies if isinstance(m, dict))
            elif category == "tv" and library_series:
                parsed = season_episode_from_text(entry.name)
                if parsed:
                    s_num, e_num = parsed
                    matched_series = [
                        s for s in library_series
                        if isinstance(s, dict) and any(matches_title(a, entry.name) for a in series_aliases(s))
                    ]
                    ep_unavailable = False
                    for ser in matched_series:
                        sid = ser.get("id")
                        if sid is None or episodes_loader is None:
                            continue
                        if sid not in episodes_cache:
                            loaded = episodes_loader(sid)
                            episodes_cache[sid] = loaded if isinstance(loaded, list) else None
                        loaded_eps = episodes_cache[sid]
                        if loaded_eps is None:
                            ep_unavailable = True
                            if sid not in reported_ep_errors:
                                reported_ep_errors.add(sid)
                                result["errors"].append(f"episodes_unavailable:{sid}")
                                result["ok"] = False
                            continue
                        if any(
                            ep.get("seasonNumber") == s_num and ep.get("episodeNumber") == e_num and ep.get("hasFile")
                            for ep in loaded_eps
                            if isinstance(ep, dict)
                        ):
                            in_library = True
                            break
                    if ep_unavailable and not in_library:
                        return None
        if in_library:
            return ("already_imported", imp_req)
        return ("orphan_timeout", default_age_sec) if age >= default_age_sec else None

    guard_failed = False
    for kind, base_resolved, base_dev, base_ino, min_age_sec in validated:
        if guard_failed:
            break
        try:
            root_entries = sorted(base_resolved.iterdir())
        except OSError as exc:
            result["errors"].append(f"listdir_failed:{kind}:root:{type(exc).__name__}")
            result["blocked"] = True
            result["ok"] = False
            guard_failed = True
            break

        scan_buckets: list[tuple[str, Path, int, int]] = []
        if kind == "complete":
            for entry in root_entries:
                if entry.name.startswith("."):
                    continue
                try:
                    est = os.lstat(entry)
                except OSError:
                    continue
                if stat.S_ISLNK(est.st_mode):
                    continue
                if stat.S_ISDIR(est.st_mode) and entry.name.lower() in CLEANUP_CATEGORIES:
                    # Never delete category root folders (movies/tv); inspect their children instead.
                    try:
                        cat_resolved = entry.resolve()
                        cat_st = os.lstat(cat_resolved)
                        if base_resolved in cat_resolved.parents and stat.S_ISDIR(cat_st.st_mode) and int(cat_st.st_dev) == base_dev:
                            scan_buckets.append((entry.name.lower(), cat_resolved, int(cat_st.st_dev), int(cat_st.st_ino)))
                    except OSError:
                        continue
                    continue
                scan_buckets.append(("", entry, base_dev, base_ino))
        else:
            for entry in root_entries:
                scan_buckets.append(("", entry, base_dev, base_ino))

        entries_to_check: list[tuple[str, Path, Path, int, int]] = []
        for cat, target, p_dev, p_ino in scan_buckets:
            if cat:
                try:
                    for child in sorted(target.iterdir()):
                        entries_to_check.append((cat, child, target, p_dev, p_ino))
                except OSError as exc:
                    result["errors"].append(f"listdir_failed:{kind}:{cat}:{type(exc).__name__}")
                    result["ok"] = False
            else:
                entries_to_check.append((cat, target, base_resolved, p_dev, p_ino))

        for cat, entry, parent_dir, parent_dev, parent_ino in entries_to_check:
            if entry.name.startswith("."):
                continue
            try:
                cand_info = _stat_cleanup_candidate(entry, base_resolved, base_dev)
                if cand_info is None:
                    continue
                resolved, st, is_dir = cand_info
                age = now - latest_mtime(str(resolved))
            except OSError as exc:
                result["errors"].append(f"stat_failed:{kind}:{sanitize_text(entry.name)}:{type(exc).__name__}")
                result["ok"] = False
                continue
            if _path_is_referenced(str(entry), active_paths) or _path_is_referenced(str(resolved), active_paths):
                continue
            if active_titles and _matches_any_title(entry.name, active_titles):
                continue
            if _is_integrity_blocked(str(entry)) or (is_dir and _has_descendant_integrity_marker(entry)):
                continue
            if kind == "complete":
                if not is_dir:
                    req_age_sec = min(min_age_sec, 2 * 3600.0) if tiered_ages else min_age_sec
                    if age < req_age_sec:
                        continue
                    reason = "temp_prefix"
                else:
                    classified = _classify_complete_reason(entry, resolved, age, min_age_sec, cat)
                    if not classified:
                        continue
                    reason, req_age_sec = classified
            else:
                req_age_sec = min_age_sec
                if age < req_age_sec:
                    continue
                reason = "incomplete_temp_prefix" if not is_dir else "incomplete_timeout"
            result["proposals"].append({"kind": kind, "path": entry.name, "reason": reason, "age_hours": round(age / 3600.0, 1)})
            if apply_actions:
                if not _check_cleanup_guard(guard, f"{kind}:{sanitize_text(entry.name)}", result):
                    guard_failed = True
                    break
                if refresh_active_refs_fn is not None:
                    fresh_titles, fresh_paths = refresh_active_refs_fn()
                    if fresh_titles is None or fresh_paths is None:
                        result["errors"].append(f"jit_queue_failed:{kind}:{sanitize_text(entry.name)}")
                        result["blocked"] = True
                        result["ok"] = False
                        guard_failed = True
                        break
                    if (
                        _path_is_referenced(str(entry), fresh_paths)
                        or _path_is_referenced(str(resolved), fresh_paths)
                        or (fresh_titles and _matches_any_title(entry.name, fresh_titles))
                    ):
                        continue
                # Re-verify base, parent, and candidate identity + marker + age right before deletion
                try:
                    cur_base = os.lstat(base_resolved)
                    cur_parent = os.lstat(parent_dir)
                    if (
                        not stat.S_ISDIR(cur_base.st_mode)
                        or int(cur_base.st_dev) != base_dev
                        or int(cur_base.st_ino) != base_ino
                        or stat.S_ISLNK(cur_parent.st_mode)
                        or not stat.S_ISDIR(cur_parent.st_mode)
                        or int(cur_parent.st_dev) != parent_dev
                        or int(cur_parent.st_ino) != parent_ino
                    ):
                        result["errors"].append(f"mount_swapped:{kind}:{sanitize_text(entry.name)}")
                        result["blocked"] = True
                        result["ok"] = False
                        guard_failed = True
                        break
                    recheck = _stat_cleanup_candidate(entry, base_resolved, base_dev)
                    if recheck is None:
                        result["errors"].append(f"candidate_changed:{kind}:{sanitize_text(entry.name)}")
                        result["ok"] = False
                        continue
                    cur_resolved, cur_st, cur_is_dir = recheck
                    if (
                        cur_is_dir != is_dir
                        or stat.S_IFMT(cur_st.st_mode) != stat.S_IFMT(st.st_mode)
                        or int(cur_st.st_dev) != int(st.st_dev)
                        or int(cur_st.st_ino) != int(st.st_ino)
                        or cur_resolved != resolved
                    ):
                        result["errors"].append(f"candidate_changed:{kind}:{sanitize_text(entry.name)}")
                        result["ok"] = False
                        continue
                    if _is_integrity_blocked(str(entry)) or (cur_is_dir and _has_descendant_integrity_marker(entry)):
                        continue
                    if (now - latest_mtime(str(entry))) < req_age_sec:
                        continue
                except OSError as exc:
                    result["errors"].append(f"jit_stat_failed:{kind}:{sanitize_text(entry.name)}:{type(exc).__name__}")
                    result["ok"] = False
                    continue
                try:
                    if cur_is_dir:
                        shutil.rmtree(entry)
                    else:
                        os.unlink(entry)
                    result["applied"].append({"kind": kind, "path": entry.name, "reason": reason})
                except OSError as exc:
                    op_name = "rmtree_failed" if cur_is_dir else "unlink_failed"
                    result["errors"].append(f"{op_name}:{kind}:{sanitize_text(entry.name)}:{type(exc).__name__}")
                    result["ok"] = False

    if result["errors"] and result["applied"]:
        result["partial_failure"] = True
    return result
def run_unfound_movies_task(
    *,
    movies: Optional[list[dict[str, Any]]],
    alerted_ids: set[str],
    grace_sec: float,
    now: float,
    queued_movie_ids: Optional[set[int]] = None,
    quality_profiles: Optional[dict[int, str]] = None,
    require_queue: bool = False,
    defer_alert_mark: bool = False,
) -> dict[str, Any]:
    """Read-only monitor emitting one-time alerts for released, unqueued monitored missing movies past grace period."""
    import datetime

    result: dict[str, Any] = {"enabled": True, "dry_run": True, "proposals": [], "applied": [], "alerts": [], "blocked": False}
    if movies is None:
        result["blocked"] = True
        result["reason"] = "radarr library unavailable"
        return result
    if require_queue and queued_movie_ids is None:
        result["blocked"] = True
        result["reason"] = "radarr queue unavailable"
        return result

    profiles = quality_profiles or {}
    cur_now = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
    queued_ids = queued_movie_ids or set()
    live_missing: set[str] = set()
    for movie in movies:
        if not isinstance(movie, dict) or movie.get("id") is None:
            continue
        mid = str(movie["id"])
        status = str(movie.get("status", "released")).lower()
        is_released = bool(movie.get("isAvailable", True)) and status not in ("announced", "tba", "in cinemas")
        if not movie.get("monitored", False) or bool(movie.get("hasFile", False)) or not is_released:
            alerted_ids.discard(mid)
            continue
        live_missing.add(mid)
        if int(movie["id"]) in queued_ids:
            continue
        added_raw = str(movie.get("added") or "")
        added_dt = parse_iso_date(added_raw)
        if added_dt == FAR_FUTURE:
            continue
        age_sec = (cur_now - added_dt).total_seconds()
        if age_sec < max(60.0, float(grace_sec)):
            continue
        if mid in alerted_ids:
            continue
        title = _safe_str(movie.get("title") or f"movie-{mid}")
        pid = movie.get("qualityProfileId")
        p_name = _safe_str(profiles.get(int(pid), "")) if isinstance(pid, (int, float)) and not isinstance(pid, bool) else ""
        alert = {
            "service": "radarr",
            "id": movie["id"],
            "title": title,
            "year": movie.get("year"),
            "tmdb_id": movie.get("tmdbId"),
            "profile_name": p_name,
            "age_hours": round(age_sec / 3600.0, 1),
        }
        result["proposals"].append(alert)
        result["alerts"].append(alert)
        if not defer_alert_mark:
            alerted_ids.add(mid)

    # Clear resolved/removed movie IDs so re-added movies can alert again later
    for old_id in list(alerted_ids):
        if old_id not in live_missing:
            alerted_ids.discard(old_id)
    return result


def run_sab_queue_control_task(
    *,
    sab: Any,
    sab_queue: Optional[dict[str, Any]],
    purge_titles: Optional[set[str]] = None,
    live_library_titles: Optional[set[str]] = None,
    enable_purge: bool = False,
    libraries_ok: bool = False,
    max_purges: int = 3,
    apply_actions: bool,
    reorder_mode: str = "priority",
    resume_paused: bool = False,
    episode_by_nzo: Optional[dict[str, int]] = None,
    season_by_nzo: Optional[dict[str, int]] = None,
    series_title_by_nzo: Optional[dict[str, str]] = None,
    active_target_nzos: Optional[set[str]] = None,
) -> dict[str, Any]:
    """Optional sequential episode ordering and deleted-title slot purge for SABnzbd."""
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "unmatched_alerts": [],
        "errors": [],
        "partial_failure": False,
        "blocked": False,
    }
    if not getattr(sab, "configured", False) or sab_queue is None:
        result.update({"ok": False, "blocked": True, "reason": "sabnzbd queue unavailable"})
        return result

    if enable_purge and purge_titles and (not libraries_ok or live_library_titles is None):
        result.update({"ok": False, "blocked": True, "reason": "libraries unavailable for safe purge (fail-closed)"})
        return result

    slots = [s for s in (sab_queue.get("slots") or []) if isinstance(s, dict) and s.get("nzo_id")]
    ep_map = episode_by_nzo or {}
    season_map = season_by_nzo or {}
    series_map = series_title_by_nzo or {}
    targets = active_target_nzos or set()

    # 0. Optional unpause of paused slots when sequential ordering runs (never overrides daemon pause)
    if resume_paused and hasattr(sab, "resume_slot"):
        for slot in slots:
            nzo_id = str(slot["nzo_id"])
            if "pause" in str(slot.get("status") or "").lower():
                title = _safe_str(slot.get("filename") or nzo_id)
                result["proposals"].append({"action": "resume_slot", "nzo_id": nzo_id, "title": title})
                if apply_actions:
                    if sab.resume_slot(nzo_id):
                        result["applied"].append({"action": "resume_slot", "nzo_id": nzo_id})
                    else:
                        result["errors"].append(f"resume_slot_failed:{nzo_id}")
                        result["ok"] = False

    # 1. Sequential TV episode ordering within same series+season
    grouped: dict[tuple[str, int], list[tuple[int, int, str, str]]] = {}
    for idx, slot in enumerate(slots):
        nzo_id = str(slot["nzo_id"])
        fname = str(slot.get("filename") or "")
        se = season_episode_from_text(fname)
        mapped_ep = ep_map.get(nzo_id)
        if isinstance(mapped_ep, bool) or not isinstance(mapped_ep, int) or mapped_ep <= 0:
            mapped_ep = None
        if se is not None:
            mapped_season = season_map.get(nzo_id)
            season_matches = (
                mapped_season is None
                or (isinstance(mapped_season, int) and not isinstance(mapped_season, bool) and mapped_season == se[0])
            )
            ep_num = mapped_ep if (mapped_ep is not None and season_matches) else se[1]
            season_num = se[0]
            series_src = fname
        else:
            mapped_season = season_map.get(nzo_id)
            mapped_series = series_map.get(nzo_id)
            if (
                mapped_ep is None
                or isinstance(mapped_season, bool)
                or not isinstance(mapped_season, int)
                or mapped_season < 0
                or not isinstance(mapped_series, str)
                or not mapped_series.strip()
            ):
                continue
            ep_num = mapped_ep
            season_num = mapped_season
            series_src = mapped_series
        norm_base = normalize_title(extract_canonical_title(series_src))
        if not norm_base:
            continue
        grouped.setdefault((norm_base, season_num), []).append((int(ep_num), idx, nzo_id, _safe_str(fname)))

    use_switch = reorder_mode == "switch" and hasattr(sab, "switch_slot")
    if use_switch:
        working_slots = list(slots)
        pos_zero_claimed = bool(working_slots and str(working_slots[0]["nzo_id"]) in targets)
        for (_base, _season), entries in grouped.items():
            # Refresh current positions from working_slots
            pos_by_nzo = {str(s["nzo_id"]): i for i, s in enumerate(working_slots)}
            refreshed = sorted(
                [(ep_num, pos_by_nzo.get(nzo_id, idx), nzo_id, title) for ep_num, idx, nzo_id, title in entries],
                key=lambda x: x[0],
            )
            if not pos_zero_claimed and targets:
                tgt = next((e for e in refreshed if e[2] in targets), None)
                if tgt and tgt[1] != 0:
                    result["proposals"].append(
                        {"action": "switch", "nzo_id": tgt[2], "episode": tgt[0], "position": 0, "title": tgt[3]}
                    )
                    pos_zero_claimed = True
                    if apply_actions:
                        if sab.switch_slot(tgt[2], 0):
                            result["applied"].append({"action": "switch", "nzo_id": tgt[2], "position": 0})
                            working_slots.insert(0, working_slots.pop(tgt[1]))
                        else:
                            result["errors"].append(f"switch_failed:{tgt[2]}")
                            result["ok"] = False
                    continue
            if len(refreshed) < 2:
                continue
            for curr_e, next_e in zip(refreshed, refreshed[1:]):
                if curr_e[1] > next_e[1]:
                    result["proposals"].append(
                        {"action": "switch", "nzo_id": curr_e[2], "episode": curr_e[0], "position": next_e[1], "title": curr_e[3]}
                    )
                    if apply_actions:
                        if sab.switch_slot(curr_e[2], next_e[1]):
                            result["applied"].append({"action": "switch", "nzo_id": curr_e[2], "position": next_e[1]})
                            moved = working_slots.pop(curr_e[1])
                            working_slots.insert(next_e[1], moved)
                        else:
                            result["errors"].append(f"switch_failed:{curr_e[2]}")
                            result["ok"] = False
                    break
    else:
        for (_base, _season), entries in grouped.items():
            if len(entries) < 2:
                continue
            by_ep = sorted(entries, key=lambda x: x[0])
            by_queue = sorted(entries, key=lambda x: x[1])
            if [e[2] for e in by_ep] == [e[2] for e in by_queue]:
                continue
            for pos, (ep_num, _idx, nzo_id, title) in enumerate(by_ep):
                target_prio = 1 if pos == 0 else (0 if pos == 1 else -1)
                result["proposals"].append({"action": "priority", "nzo_id": nzo_id, "episode": ep_num, "priority": target_prio, "title": title})
                if apply_actions:
                    if sab.queue_priority(nzo_id, target_prio):
                        result["applied"].append({"action": "priority", "nzo_id": nzo_id, "priority": target_prio})
                    else:
                        result["errors"].append(f"priority_failed:{nzo_id}")
                        result["ok"] = False

    # 2. Optional purge of slots matching explicitly deleted titles (sequel-safe, del_files=False)
    if enable_purge and purge_titles:
        purge_specs = [
            (str(t), extract_title_number_tokens(extract_canonical_title(str(t))))
            for t in purge_titles
            if t and str(t).strip()
        ]
        live_titles = live_library_titles or set()
        purge_candidates: list[tuple[str, str]] = []
        for slot in slots:
            fname = str(slot.get("filename") or "")
            fname_tokens = extract_title_number_tokens(extract_canonical_title(fname))
            matched_deleted = any(
                matches_title(pt, fname) and fname_tokens == p_tokens
                for pt, p_tokens in purge_specs
            )
            if not matched_deleted:
                continue
            if live_titles and _matches_any_title(fname, live_titles):
                continue
            purge_candidates.append((str(slot["nzo_id"]), _safe_str(fname)))
        if len(purge_candidates) > max(1, int(max_purges)):
            result.update({"ok": False, "blocked": True, "reason": f"max_purges_exceeded:{len(purge_candidates)}>{max_purges}"})
            return result
        for nzo_id, title in purge_candidates:
            result["proposals"].append({"action": "purge", "nzo_id": nzo_id, "title": title})
            if apply_actions:
                if sab.delete_queue_item(nzo_id, del_files=False):
                    result["applied"].append({"action": "purge", "nzo_id": nzo_id})
                else:
                    result["errors"].append(f"purge_failed:{nzo_id}")
                    result["ok"] = False

    if result["errors"] and result["applied"]:
        result["partial_failure"] = True
    return result


def run_force_import_task(
    *,
    app_name: str,
    client: Any,
    queue_records: Optional[list[dict[str, Any]]],
    downloads_dir: str,
    mount_ok: bool,
    apply_actions: bool,
    min_size_mb: float = 50.0,
    min_episode_size_mb: Optional[float] = None,
    claims: Optional[ImportClaimTracker] = None,
    in_flight: Optional[dict[str, dict[str, Any]]] = None,
    blocked_first_seen: Optional[dict[str, float]] = None,
    settle_sec: float = 0.0,
    timeout_sec: float = MANUAL_IMPORT_TIMEOUT_SEC,
    now: float = 0.0,
    validate_media_files: bool = False,
    require_ffprobe: bool = False,
) -> dict[str, Any]:
    """Optional ManualImport fallback for blocked completed downloads (strict containment & uniqueness)."""
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "settled": [],
        "unmatched_alerts": [],
        "errors": [],
        "partial_failure": False,
        "blocked": False,
    }
    if not mount_ok:
        result.update({"ok": False, "blocked": True, "reason": "mount_guard failed"})
        return result
    if not downloads_dir:
        result.update({"ok": False, "blocked": True, "reason": "MEDIA_SYNC_DOWNLOADS_DIR not set"})
        return result
    if queue_records is None:
        result.update({"ok": False, "blocked": True, "reason": f"{app_name} queue unavailable"})
        return result
    base = Path(downloads_dir)
    if not base.is_dir() or base.is_symlink():
        result.update({"ok": False, "blocked": True, "reason": "downloads_dir missing or symlink"})
        return result
    base_resolved = base.resolve()
    try:
        base_dev = os.stat(base_resolved).st_dev
    except OSError:
        result.update({"ok": False, "blocked": True, "reason": "downloads_dir unreadable"})
        return result

    eff_mb = (
        float(min_episode_size_mb)
        if (app_name == "sonarr" and min_episode_size_mb is not None)
        else float(min_size_mb)
    )
    min_bytes = int(max(1.0, eff_mb) * 1024 * 1024)
    prefix = f"{app_name}:"
    cur_now = now if now > 0 else time.monotonic()

    # 1. Poll & settle previously dispatched in-flight ManualImport jobs.
    just_settled_keys: set[str] = set()
    if in_flight is not None:
        for ikey, entry in list(in_flight.items()):
            if not ikey.startswith(prefix):
                continue
            qid = entry.get("queue_id")
            fresh: Optional[dict[str, Any]] = None
            if app_name == "sonarr" and entry.get("episode_id") and hasattr(client, "episode"):
                fresh = client.episode(entry["episode_id"])
            elif app_name == "radarr" and entry.get("movie_id") and hasattr(client, "movie"):
                fresh = client.movie(entry["movie_id"])
            if isinstance(fresh, dict) and fresh.get("hasFile"):
                if apply_actions and qid is not None:
                    if not _remove_queue_orphan(client, qid):
                        result["errors"].append(f"in_flight_cleanup_failed:{app_name}:{qid}")
                        result["ok"] = False
                if claims is not None:
                    for cp in entry.get("paths") or []:
                        claims.release(str(cp))
                in_flight.pop(ikey, None)
                just_settled_keys.add(ikey)
                result["settled"].append({"service": app_name, "queue_id": qid, "title": entry.get("title", "")})
            elif (cur_now - float(entry.get("first_seen", cur_now))) > max(1.0, float(timeout_sec)):
                result["errors"].append(f"manual_import_timeout:{app_name}:{qid}")
                result["ok"] = False
                if claims is not None:
                    for cp in entry.get("paths") or []:
                        claims.release(str(cp))
                in_flight.pop(ikey, None)

    active_blocked: set[str] = set()
    for rec in queue_records:
        if not isinstance(rec, dict):
            continue
        if not is_blocked_queue_record(rec):
            continue
        qid = rec.get("id")
        tkey = f"{app_name}:{qid}" if qid is not None else f"{app_name}:{rec.get('downloadId') or rec.get('title') or ''}"
        if tkey in just_settled_keys or (in_flight is not None and tkey in in_flight):
            continue
        active_blocked.add(tkey)
        if blocked_first_seen is not None and settle_sec > 0.0:
            first = blocked_first_seen.setdefault(tkey, cur_now)
            if max(0.0, cur_now - first) < float(settle_sec):
                continue

        out_raw = str(rec.get("outputPath") or "").strip()
        title = _safe_str(rec.get("title") or out_raw)
        path_ok = False
        out_path: Optional[Path] = None
        if out_raw:
            out_path = Path(out_raw)
            if not out_path.is_symlink() and _path_within_dir(out_path, base_resolved) and not _is_integrity_blocked(out_raw, stop_at=base_resolved):
                try:
                    if path_exists_safe(out_raw) and not is_dir_empty_safe(out_raw) and os.stat(out_path.resolve()).st_dev == base_dev:
                        path_ok = True
                except OSError:
                    path_ok = False
            elif _is_integrity_blocked(out_raw, stop_at=base_resolved):
                continue

        # Already-imported stale blocked entry (path removed/empty, file now exists in *arr)
        if not path_ok:
            if qid is not None and (not out_raw or (out_path is not None and not out_path.is_symlink() and _path_within_dir(out_path, base_resolved))):
                fresh_item: Optional[dict[str, Any]] = None
                if app_name == "radarr" and rec.get("movieId") and hasattr(client, "movie"):
                    fresh_item = client.movie(rec["movieId"])
                elif app_name == "sonarr" and rec.get("episodeId") and hasattr(client, "episode"):
                    fresh_item = client.episode(rec["episodeId"])
                if isinstance(fresh_item, dict) and fresh_item.get("hasFile"):
                    result["proposals"].append({"service": app_name, "queue_id": qid, "action": "cleanup_imported", "title": title})
                    if apply_actions:
                        if _remove_queue_orphan(client, qid):
                            result["applied"].append({"service": app_name, "queue_id": qid, "action": "cleanup_imported", "title": title})
                        else:
                            result["errors"].append(f"cleanup_imported_failed:{app_name}:{qid}")
                            result["ok"] = False
            continue

        assert out_path is not None
        rec_movie_id = _safe_int_id(rec.get("movieId") or (rec.get("movie") or {}).get("id")) if app_name == "radarr" else None
        rec_series_id = _safe_int_id(rec.get("seriesId") or (rec.get("series") or {}).get("id")) if app_name == "sonarr" else None
        parsed_title_se = season_episode_from_text(title) if app_name == "sonarr" else None
        title_is_multi = is_multi_episode_text(title) if app_name == "sonarr" else False
        rec_ep_obj = rec.get("episode") if isinstance(rec.get("episode"), dict) else {}
        rec_ep_id: Optional[int] = None
        rec_ep_se: Optional[tuple[int, int]] = None
        target_season: Optional[int] = None
        target_episode: Optional[int] = None
        if app_name == "sonarr":
            raw_rec_ep_id = rec.get("episodeId")
            raw_obj_ep_id = rec_ep_obj.get("id")
            if raw_rec_ep_id is not None and (isinstance(raw_rec_ep_id, float) or _safe_int_id(raw_rec_ep_id) is None):
                continue
            if raw_obj_ep_id is not None and (isinstance(raw_obj_ep_id, float) or _safe_int_id(raw_obj_ep_id) is None):
                continue
            eid_top = _safe_int_id(raw_rec_ep_id)
            eid_obj = _safe_int_id(raw_obj_ep_id)
            if eid_top is not None and eid_obj is not None and eid_top != eid_obj:
                continue
            rec_ep_id = eid_top if eid_top is not None else eid_obj

            rs = rec_ep_obj.get("seasonNumber")
            re_num = rec_ep_obj.get("episodeNumber")
            if (rs is not None and (isinstance(rs, bool) or not isinstance(rs, int) or rs < 0)) or (
                re_num is not None and (isinstance(re_num, bool) or not isinstance(re_num, int) or re_num < 0)
            ):
                continue
            if rs is not None and re_num is not None:
                rec_ep_se = (rs, re_num)

            if title_is_multi and (rec_ep_id is not None or rec_ep_se is not None):
                continue
            if parsed_title_se is not None and not title_is_multi and rec_ep_se is not None and parsed_title_se != rec_ep_se:
                continue
            if rec_ep_se is not None:
                target_season, target_episode = rec_ep_se
            elif parsed_title_se is not None and not title_is_multi:
                target_season, target_episode = parsed_title_se

        cands = client.manual_import_candidates(out_raw)
        if cands is None:
            result["errors"].append(f"manual_import_query_failed:{app_name}")
            result["ok"] = False
            continue
        if not isinstance(cands, list):
            continue
        valid_files: list[dict[str, Any]] = []
        for cand in cands:
            if not isinstance(cand, dict) or not cand.get("path"):
                continue
            cand_path = Path(str(cand["path"]))
            cand_path_str = str(cand_path)
            if cand_path.is_symlink() or not _path_within_dir(cand_path, base_resolved):
                continue
            if _is_integrity_blocked(cand_path_str, stop_at=base_resolved):
                continue
            if is_junk_path(cand_path_str):
                continue
            parsed_cand_se = season_episode_from_text(cand_path_str) if app_name == "sonarr" else None
            if cand_path.exists():
                try:
                    st = os.stat(cand_path.resolve())
                    if not cand_path.is_file() or st.st_dev != base_dev:
                        continue
                except OSError:
                    continue
                if validate_media_files:
                    mtype = "movie" if app_name == "radarr" else "tv"
                    exp_rt = (
                        (rec.get("movie") or {}).get("runtime")
                        if app_name == "radarr"
                        else (rec.get("series") or {}).get("runtime")
                    )
                    is_sp = bool(
                        app_name == "sonarr"
                        and (
                            (parsed_cand_se is not None and parsed_cand_se[0] == 0)
                            or target_season == 0
                        )
                    )
                    v_ok, _v_reason = validate_video_file(
                        cand_path_str,
                        media_type=mtype,
                        expected_runtime_min=int(exp_rt) if exp_rt else None,
                        is_special=is_sp,
                        min_movie_bytes=int(max(1.0, float(min_size_mb)) * 1024 * 1024),
                        min_episode_bytes=min_bytes,
                        require_ffprobe=require_ffprobe,
                    )
                    if not v_ok:
                        continue
            if int(cand.get("size") or 0) < min_bytes:
                continue
            if has_fatal_import_rejection(_rejection_text(cand.get("rejections"))):
                continue
            if app_name == "radarr":
                cand_mid = _safe_int_id((cand.get("movie") or {}).get("id")) if isinstance(cand.get("movie"), dict) else None
                if cand_mid is None and rec_movie_id is None:
                    continue
                if cand_mid is not None and rec_movie_id is not None and cand_mid != rec_movie_id:
                    continue
            else:
                cand_sid = _safe_int_id((cand.get("series") or {}).get("id")) if isinstance(cand.get("series"), dict) else None
                if cand_sid is None and rec_series_id is None:
                    continue
                if cand_sid is not None and rec_series_id is not None and cand_sid != rec_series_id:
                    continue
            valid_files.append(cand)

        if not valid_files:
            continue

        payload_files: list[dict[str, Any]] = []
        claimed_paths: list[str] = []
        target_movie_id = 0
        target_ep_id = 0
        dl_id = rec.get("downloadId")

        if app_name == "radarr":
            if len(valid_files) != 1:
                continue
            picked = valid_files[0]
            picked_path = str(picked["path"])
            cand_mid = _safe_int_id((picked.get("movie") or {}).get("id")) if isinstance(picked.get("movie"), dict) else None
            target_movie_id = cand_mid or rec_movie_id or 0
            if not target_movie_id:
                continue
            if claims is not None and not claims.claim(picked_path, now=cur_now):
                continue
            claimed_paths.append(picked_path)
            pf = _build_import_file_metadata(
                picked,
                hint=picked_path or title,
                folder_name=out_path.name,
                download_id=dl_id,
            )
            pf["movieId"] = target_movie_id
            payload_files.append(pf)
        else:
            eff_sid = rec_series_id or _safe_int_id((valid_files[0].get("series") or {}).get("id"))
            if not eff_sid:
                continue
            real_eps: Optional[list[dict[str, Any]]] = None
            valid_ep_ids: Optional[set[int]] = None
            ep_by_id: dict[int, dict[str, Any]] = {}
            if hasattr(client, "episodes"):
                real_eps = client.episodes(eff_sid)
                if real_eps is None:
                    result["errors"].append(f"force_episodes_unavailable:{app_name}:{eff_sid}")
                    result["ok"] = False
                    continue
                if isinstance(real_eps, list):
                    valid_ep_ids = set()
                    for e in real_eps:
                        if isinstance(e, dict) and not isinstance(e.get("id"), float) and (eid := _safe_int_id(e.get("id"))) is not None:
                            valid_ep_ids.add(eid)
                            ep_by_id[eid] = e

            def _ep_obj_se(ep_obj: dict[str, Any]) -> Optional[tuple[int, int]]:
                s_val = ep_obj.get("seasonNumber")
                e_val = ep_obj.get("episodeNumber")
                if (
                    isinstance(s_val, int)
                    and not isinstance(s_val, bool)
                    and s_val >= 0
                    and isinstance(e_val, int)
                    and not isinstance(e_val, bool)
                    and e_val >= 0
                ):
                    return (s_val, e_val)
                return None

            target_ep_lookup: Optional[int] = None
            if rec_ep_id is not None:
                if valid_ep_ids is not None and rec_ep_id not in valid_ep_ids:
                    continue
                ep_rec = ep_by_id.get(rec_ep_id)
                id_se = _ep_obj_se(ep_rec) if ep_rec is not None else None
                if id_se is not None:
                    if rec_ep_se is not None and id_se != rec_ep_se:
                        continue
                    if parsed_title_se is not None and not title_is_multi and id_se != parsed_title_se:
                        continue
                    if target_season is None or target_episode is None:
                        target_season, target_episode = id_se
                target_ep_lookup = rec_ep_id
            if target_season is not None and target_episode is not None and isinstance(real_eps, list):
                matching_ids = [
                    eid for e in real_eps
                    if isinstance(e, dict)
                    and _ep_obj_se(e) == (target_season, target_episode)
                    and not isinstance(e.get("id"), float)
                    and (eid := _safe_int_id(e.get("id"))) is not None
                ]
                if len(matching_ids) > 1:
                    continue
                if len(matching_ids) == 1:
                    if rec_ep_id is not None and matching_ids[0] != rec_ep_id:
                        continue
                    target_ep_lookup = matching_ids[0]

            def _resolve_tv_ep_ids(c: dict[str, Any]) -> list[int]:
                raw_entries = c.get("episodes")
                if raw_entries is not None and raw_entries != []:
                    if not isinstance(raw_entries, list):
                        return []
                    raw_c_eps: list[int] = []
                    for e in raw_entries:
                        if not isinstance(e, dict):
                            return []
                        raw_eid = e.get("id")
                        if isinstance(raw_eid, float):
                            return []
                        eid = _safe_int_id(raw_eid)
                        if eid is None:
                            return []
                        raw_c_eps.append(eid)
                    unique_c_eps = list(dict.fromkeys(raw_c_eps))
                    # Explicit candidate episode IDs must all match real Sonarr IDs; never drop bad IDs or override by filename.
                    if valid_ep_ids is not None and any(eid not in valid_ep_ids for eid in unique_c_eps):
                        return []
                    return unique_c_eps
                cp_str = str(c["path"])
                if is_multi_episode_text(cp_str):
                    return []
                se = season_episode_from_text(cp_str)
                if se is not None and isinstance(real_eps, list):
                    found_ids = [
                        eid for e in real_eps
                        if isinstance(e, dict)
                        and _ep_obj_se(e) == se
                        and not isinstance(e.get("id"), float)
                        and (eid := _safe_int_id(e.get("id"))) is not None
                    ]
                    if len(found_ids) == 1:
                        return found_ids
                return []

            if (target_season is not None and target_episode is not None) or target_ep_lookup is not None:
                matched_cands: list[tuple[dict[str, Any], list[int]]] = []
                for c in valid_files:
                    cp_str = str(c["path"])
                    if is_multi_episode_text(cp_str):
                        continue
                    c_ep_ids = _resolve_tv_ep_ids(c)
                    # Fail closed on missing or multi-episode candidate IDs; never narrow conflicting IDs to a single guess.
                    if len(c_ep_ids) != 1:
                        continue
                    cid = c_ep_ids[0]
                    cand_se = season_episode_from_text(cp_str)
                    if cand_se is not None and target_season is not None and target_episode is not None and cand_se != (target_season, target_episode):
                        continue
                    if target_ep_lookup is not None and cid != target_ep_lookup:
                        continue
                    if cand_se is not None and cid in ep_by_id:
                        id_se = _ep_obj_se(ep_by_id[cid])
                        if id_se is not None and id_se != cand_se:
                            continue
                    if target_ep_lookup is None and cand_se is None:
                        continue
                    if target_ep_lookup is None and isinstance(real_eps, list):
                        if cid not in ep_by_id or _ep_obj_se(ep_by_id[cid]) != (target_season, target_episode):
                            continue
                    matched_cands.append((c, [cid]))
                if len(matched_cands) != 1:
                    continue
                chosen_pairs = matched_cands
            else:
                if title_is_multi and len(valid_files) == 1:
                    continue
                # Multi-file TV / season pack: every file must map unambiguously to one distinct episode with no marker conflict.
                chosen_pairs = []
                seen_ep_ids: set[int] = set()
                ambiguous = False
                for c in valid_files:
                    cp_str = str(c["path"])
                    if is_multi_episode_text(cp_str):
                        ambiguous = True
                        break
                    c_ep_ids = _resolve_tv_ep_ids(c)
                    if len(c_ep_ids) != 1 or c_ep_ids[0] in seen_ep_ids:
                        ambiguous = True
                        break
                    cid = c_ep_ids[0]
                    cand_se = season_episode_from_text(cp_str)
                    if cand_se is not None and cid in ep_by_id:
                        id_se = _ep_obj_se(ep_by_id[cid])
                        if id_se is not None and id_se != cand_se:
                            ambiguous = True
                            break
                    seen_ep_ids.add(cid)
                    chosen_pairs.append((c, [cid]))
                if ambiguous or not chosen_pairs:
                    continue

            all_claimed = True
            for c, c_ep_ids in chosen_pairs:
                cp_str = str(c["path"])
                if claims is not None and not claims.claim(cp_str, now=cur_now):
                    all_claimed = False
                    break
                claimed_paths.append(cp_str)
                pf = _build_import_file_metadata(
                    c,
                    hint=cp_str or title,
                    folder_name=out_path.name,
                    download_id=dl_id,
                )
                pf["seriesId"] = eff_sid
                pf["episodeIds"] = c_ep_ids
                payload_files.append(pf)
            if not all_claimed or not payload_files:
                if claims is not None:
                    for cp_str in claimed_paths:
                        claims.release(cp_str)
                continue
            target_ep_id = payload_files[0]["episodeIds"][0]

        cmd = {"name": "ManualImport", "files": payload_files}
        result["proposals"].append({"service": app_name, "title": title, "path": sanitize_text(claimed_paths[0])})
        if apply_actions:
            if client.post_command(cmd):
                result["applied"].append({"service": app_name, "title": title})
                if in_flight is not None and qid is not None:
                    in_flight[tkey] = {
                        "queue_id": qid,
                        "movie_id": target_movie_id or None,
                        "episode_id": target_ep_id or None,
                        "title": title,
                        "first_seen": cur_now,
                        "paths": list(claimed_paths),
                    }
            else:
                if claims is not None:
                    for cp_str in claimed_paths:
                        claims.release(cp_str)
                result["errors"].append(f"manual_import_cmd_failed:{app_name}")
                result["ok"] = False
        elif claims is not None:
            for cp_str in claimed_paths:
                claims.release(cp_str)

    if blocked_first_seen is not None:
        for k in list(blocked_first_seen):
            if k.startswith(prefix) and k not in active_blocked:
                blocked_first_seen.pop(k, None)

    if result["errors"] and result["applied"]:
        result["partial_failure"] = True
    return result


def run_orphan_alias_import_task(
    *,
    app_name: str,
    client: Any,
    library_items: Optional[list[dict[str, Any]]],
    active_titles: Optional[set[str]],
    downloads_dir: str,
    mount_ok: bool,
    now: float,
    settle_sec: float = 180.0,
    min_size_mb: float = 50.0,
    min_episode_size_mb: Optional[float] = None,
    apply_actions: bool = False,
    active_paths: Optional[set[str]] = None,
    active_download_ids: Optional[set[str]] = None,
    claims: Optional[ImportClaimTracker] = None,
    recent_imports: Optional[dict[str, float]] = None,
    recent_cooldown_sec: float = RECENT_IMPORT_COOLDOWN_SEC,
    validate_media_files: bool = False,
    require_ffprobe: bool = False,
) -> dict[str, Any]:
    """Propose (or opt-in apply) ManualImport for settled orphaned folders matching exactly one library item.

    Skips folders referenced by active queues, symlinks, cross-device paths, samples,
    ambiguous multi-matches, or undersized files.
    """
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "unmatched_alerts": [],
        "errors": [],
        "partial_failure": False,
        "blocked": False,
    }
    if not mount_ok:
        result.update({"ok": False, "blocked": True, "reason": "mount_guard failed"})
        return result
    if not downloads_dir:
        result.update({"ok": False, "blocked": True, "reason": "MEDIA_SYNC_DOWNLOADS_DIR not set"})
        return result
    if library_items is None or active_titles is None:
        result.update({"ok": False, "blocked": True, "reason": "library or active queue unavailable (fail-closed)"})
        return result

    base = Path(downloads_dir)
    if not base.is_dir() or base.is_symlink():
        result.update({"ok": False, "blocked": True, "reason": "downloads_dir missing or symlink"})
        return result
    base_resolved = base.resolve()
    try:
        base_dev = os.stat(base_resolved).st_dev
    except OSError:
        result.update({"ok": False, "blocked": True, "reason": "downloads_dir unreadable"})
        return result

    if recent_imports is not None:
        for rk in list(recent_imports):
            if (now - float(recent_imports[rk])) > max(0.0, float(recent_cooldown_sec)):
                recent_imports.pop(rk, None)

    media_type = "movie" if app_name == "radarr" else "tv"
    eff_mb = (
        float(min_episode_size_mb)
        if (app_name == "sonarr" and min_episode_size_mb is not None)
        else float(min_size_mb)
    )
    min_bytes = int(max(1.0, eff_mb) * 1024 * 1024)
    dl_ids = active_download_ids or set()

    for entry in _orphan_scan_entries(base_resolved, app_name, base_dev):
        if _is_integrity_blocked(str(entry), stop_at=base_resolved):
            continue
        if claims is not None and claims.is_claimed(str(entry), now=now):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
            if st.st_dev != base_dev:
                continue
            if (now - latest_mtime(str(entry))) < max(0.0, float(settle_sec)):
                continue
        except OSError:
            continue
        if _path_is_referenced(str(entry), active_paths):
            continue
        if active_titles and _matches_any_title(entry.name, active_titles):
            continue

        # Require strictly unambiguous single library match (checks original/clean/alternate titles)
        matches = [
            it for it in library_items
            if isinstance(it, dict) and match_orphan_candidate(entry.name, [it], media_type=media_type) is not None
        ]
        if len(matches) != 1:
            has_video = False
            try:
                for root_p, _, files in os.walk(entry, followlinks=False):
                    for fname in files:
                        low = fname.lower()
                        if low.endswith(VIDEO_EXTENSIONS) and not is_junk_path(str(Path(root_p) / fname)):
                            fpath = Path(root_p) / fname
                            if not fpath.is_symlink() and fpath.stat(follow_symlinks=False).st_size >= min_bytes:
                                has_video = True
                                break
                    if has_video:
                        break
            except OSError:
                has_video = False
            if has_video:
                result["unmatched_alerts"].append(
                    {
                        "service": app_name,
                        "folder": sanitize_text(entry.name)[:120],
                        "reason": "ambiguous_match" if len(matches) > 1 else "no_library_match",
                    }
                )
            continue

        cands = client.manual_import_candidates(str(entry))
        if cands is None:
            result["errors"].append(f"orphan_manual_import_query_failed:{app_name}")
            result["ok"] = False
            continue
        if not isinstance(cands, list):
            continue
        target = matches[0]
        entry_resolved = entry.resolve()
        valid_files: list[dict[str, Any]] = []
        for cand in cands:
            if not isinstance(cand, dict) or not cand.get("path"):
                continue
            cp = Path(str(cand["path"]))
            cp_str = str(cp)
            if cp.is_symlink() or not _path_within_dir(cp, entry_resolved):
                continue
            if _is_integrity_blocked(cp_str, stop_at=base_resolved) or is_junk_path(cp_str):
                continue
            if cand.get("downloadId") and str(cand["downloadId"]) in dl_ids:
                continue
            norm_cp = os.path.normpath(cp_str)
            if recent_imports is not None and norm_cp in recent_imports:
                continue
            if claims is not None and claims.is_claimed(norm_cp, now=now):
                continue
            parsed_cp_se = season_episode_from_text(cp_str) if app_name == "sonarr" else None
            if cp.exists():
                try:
                    if not cp.is_file() or os.stat(cp.resolve()).st_dev != base_dev:
                        continue
                except OSError:
                    continue
                if validate_media_files:
                    exp_rt = target.get("runtime")
                    v_ok, _v_reason = validate_video_file(
                        cp_str,
                        media_type=media_type,
                        expected_runtime_min=int(exp_rt) if exp_rt else None,
                        is_special=bool(parsed_cp_se is not None and parsed_cp_se[0] == 0),
                        min_movie_bytes=int(max(1.0, float(min_size_mb)) * 1024 * 1024),
                        min_episode_bytes=min_bytes,
                        require_ffprobe=require_ffprobe,
                    )
                    if not v_ok:
                        continue
            if int(cand.get("size") or 0) < min_bytes or has_fatal_import_rejection(_rejection_text(cand.get("rejections"))):
                continue
            valid_files.append(cand)
        if not valid_files:
            continue

        payload_files: list[dict[str, Any]] = []
        picked_paths: list[str] = []
        if app_name == "radarr":
            if len(valid_files) != 1:
                continue
            tid = _safe_int_id(target.get("id"))
            if not tid:
                continue
            picked = valid_files[0]
            picked_path = str(picked["path"])
            pf = _build_import_file_metadata(picked, hint=picked_path or entry.name, folder_name=entry.name)
            pf["movieId"] = tid
            payload_files.append(pf)
            picked_paths.append(picked_path)
        else:
            sid = _safe_int_id(target.get("id"))
            if not sid:
                continue
            real_eps: Optional[list[dict[str, Any]]] = None
            valid_ep_ids: Optional[set[int]] = None
            if hasattr(client, "episodes"):
                real_eps = client.episodes(sid)
                if real_eps is None:
                    result["errors"].append(f"orphan_episodes_unavailable:{app_name}:{sid}")
                    result["ok"] = False
                    continue
                if isinstance(real_eps, list):
                    valid_ep_ids = {
                        eid for e in real_eps
                        if isinstance(e, dict) and (eid := _safe_int_id(e.get("id"))) is not None
                    }
            seen_ep_ids: set[int] = set()
            ambiguous = False
            for picked in valid_files:
                picked_path = str(picked["path"])
                raw_ep_ids = [
                    eid for e in (picked.get("episodes") or [])
                    if isinstance(e, dict) and (eid := _safe_int_id(e.get("id"))) is not None
                ]
                if raw_ep_ids:
                    # Explicit candidate episode IDs must match real Sonarr IDs; never override bogus IDs by filename.
                    ep_ids = [eid for eid in raw_ep_ids if eid in valid_ep_ids] if valid_ep_ids is not None else raw_ep_ids
                else:
                    ep_ids = []
                    if isinstance(real_eps, list):
                        if is_multi_episode_text(picked_path):
                            ambiguous = True
                            break
                        parsed = season_episode_from_text(picked_path)
                        if parsed is not None:
                            matched_id = next(
                                (
                                    eid for e in real_eps
                                    if isinstance(e, dict)
                                    and e.get("seasonNumber") == parsed[0]
                                    and e.get("episodeNumber") == parsed[1]
                                    and (eid := _safe_int_id(e.get("id"))) is not None
                                ),
                                None,
                            )
                            if matched_id is not None:
                                ep_ids = [matched_id]
                if not ep_ids or any(eid in seen_ep_ids for eid in ep_ids):
                    ambiguous = True
                    break
                seen_ep_ids.update(ep_ids)
                pf = _build_import_file_metadata(picked, hint=picked_path or entry.name, folder_name=entry.name)
                pf["seriesId"] = sid
                pf["episodeIds"] = ep_ids
                payload_files.append(pf)
                picked_paths.append(picked_path)
            if ambiguous or not payload_files:
                continue

        claimed_paths: list[str] = []
        all_claimed = True
        for pp in picked_paths:
            if claims is not None and not claims.claim(pp, now=now):
                all_claimed = False
                break
            claimed_paths.append(pp)
        if not all_claimed:
            if claims is not None:
                for pp in claimed_paths:
                    claims.release(pp)
            continue

        title = _safe_str(target.get("title") or entry.name)
        result["proposals"].append({"service": app_name, "title": title, "folder": sanitize_text(entry.name), "files": len(payload_files)})
        if apply_actions:
            if client.post_command({"name": "ManualImport", "files": payload_files}):
                result["applied"].append({"service": app_name, "title": title, "folder": sanitize_text(entry.name), "files": len(payload_files)})
                if recent_imports is not None:
                    for pp in picked_paths:
                        recent_imports[os.path.normpath(pp)] = now
            else:
                if claims is not None:
                    for pp in claimed_paths:
                        claims.release(pp)
                result["errors"].append(f"orphan_manual_import_cmd_failed:{app_name}")
                result["ok"] = False
        elif claims is not None:
            for pp in claimed_paths:
                claims.release(pp)

    if result["errors"] and result["applied"]:
        result["partial_failure"] = True
    return result


def run_sab_tuning_apply_task(
    *,
    sab: Any,
    misc_cfg: Optional[dict[str, Any]],
    backup_store: dict[str, Any],
    apply_actions: bool,
) -> dict[str, Any]:
    """Optional read-before-write SABnzbd misc tuning apply with rollback backup snapshot."""
    result: dict[str, Any] = {"enabled": True, "ok": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "errors": [], "blocked": False}
    if not getattr(sab, "configured", False) or not isinstance(misc_cfg, dict):
        result["ok"] = False
        result["blocked"] = True
        result["reason"] = "sabnzbd misc config unavailable"
        return result
    diff = compute_tuning_diff(misc_cfg)
    for key, target_val in diff.items():
        prev_val = misc_cfg.get(key)
        result["proposals"].append({"keyword": key, "from": sanitize_text(prev_val), "to": target_val})
        if apply_actions:
            backup_store.setdefault(key, "" if prev_val is None else str(prev_val))
            if sab.set_misc_config(key, target_val):
                result["applied"].append({"keyword": key, "to": target_val})
            else:
                result["ok"] = False
                result["errors"].append(f"set_misc_failed:{key}")
    return result


def render_pipeline_summary(summary: dict[str, Any]) -> str:
    """Render a neutral Markdown status summary from a media-sync cycle dict."""
    lines = [
        "# media-sync Pipeline Summary",
        f"- Mode: `{'dry-run' if summary.get('dry_run', True) else 'apply'}`",
        f"- Mount Guard: `{'ok' if summary.get('mount_ok') else 'blocked'}`",
        f"- Configured Services: `{', '.join(summary.get('configured_services') or []) or 'none'}`",
        f"- Queue Issues: `{len(summary.get('queue_issues') or [])}`",
        f"- Progress Cards: `{len(summary.get('progress_cards') or [])}`",
        f"- Errors: `{len(summary.get('errors') or [])}`",
    ]
    tasks = summary.get("tasks") or {}
    if tasks:
        lines.append("\n## Optional Tasks")
        for name, data in sorted(tasks.items()):
            props = len((data or {}).get("proposals") or [])
            app = len((data or {}).get("applied") or [])
            blocked = (data or {}).get("blocked", False)
            lines.append(f"- `{name}`: proposals={props}, applied={app}, blocked={blocked}")
    return "\n".join(lines)
