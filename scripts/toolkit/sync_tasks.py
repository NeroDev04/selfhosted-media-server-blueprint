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
import time
from typing import Any, Callable, Optional

from .http_client import sanitize_text
from .media_check import FAR_FUTURE, is_junk_path, parse_iso_date, validate_video_file
from .media_titles import (
    extract_canonical_title,
    extract_title_number_tokens,
    matches_title,
    normalize_title,
    season_episode_from_text,
    series_aliases,
)
from .storage import VIDEO_EXTENSIONS, folder_has_videos, is_dir_empty_safe, latest_mtime, path_exists_safe
from .sync_config import SyncSettings
from .sync_media_ops import (
    ImportClaimTracker,
    RetryCircuitBreaker,
    classify_queue_record,
    identity_keys,
    is_blocked_queue_record,
    is_delayed_queue_record,
    is_orphaned_queue_record,
    is_sab_processing_status,
    match_orphan_candidate,
    queue_tracker_key,
    sab_status_map,
)
from .sync_queue import compute_tuning_diff

MAX_RECOVERY_RECORDS = 100
INTEGRITY_BLOCKED_MARKER = ".media_integrity_blocked"
RE_NUMERIC_DUP_SUFFIX = re.compile(r"\.\d+$")
RE_OBFUSCATED_NAME = re.compile(r"^[a-zA-Z0-9]{16,}$")
RE_YEAR_TOKEN = re.compile(r"\b(19\d\d|20\d\d)\b")
TEMP_CLEANUP_PREFIXES = ("_FAILED_", "_UNPACK_")
CLEANUP_CATEGORIES = ("movies", "tv")
TITLE_STOPWORDS = frozenset({"the", "der", "die", "das", "ein", "eine", "and", "und", "of", "for", "with"})
MANUAL_IMPORT_TIMEOUT_SEC = 60.0
RECENT_IMPORT_COOLDOWN_SEC = 180.0


def _is_integrity_blocked(path: str) -> bool:
    """Return True when a folder or its immediate parent carries the integrity block marker."""
    if not path:
        return False
    try:
        if os.path.isdir(path) and os.path.exists(os.path.join(path, INTEGRITY_BLOCKED_MARKER)):
            return True
        parent = os.path.dirname(path)
        if parent and os.path.exists(os.path.join(parent, INTEGRITY_BLOCKED_MARKER)):
            return True
    except OSError:
        return False
    return False


def _safe_str(val: Any) -> str:
    return sanitize_text(str(val or "")).strip()


def run_auto_import_task(
    *,
    app_name: str,
    client: Any,
    queue_records: Optional[list[dict[str, Any]]],
    mount_ok: bool,
    apply_actions: bool,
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
    aliases = series_aliases(movie)
    if any(matches_title(alias, folder_name) for alias in aliases):
        return True
    canon = normalize_title(extract_canonical_title(folder_name))
    if not canon:
        return False
    folder_words = set(canon.split())
    movie_year = str(movie.get("year") or "")
    folder_years = set(RE_YEAR_TOKEN.findall(folder_name))
    if movie_year and folder_years and movie_year not in folder_years:
        return False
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
        key = f"heal:{app_name}:{qid}:{title}"
        allowed, _ = breaker.should_attempt(key, now=now)
        if not allowed:
            continue
        object_id = rec.get("episodeId") if app_name == "sonarr" else rec.get("movieId")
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
            use_explicit_search = bool(object_id) and hasattr(client, "post_command")
            ok = client.remove_queue_item(qid, blocklist=True, skip_redownload=use_explicit_search)
            breaker.record_failure(key, now=now)
            if ok:
                first_seen.pop(tkey, None)
                if use_explicit_search:
                    search_cmd = (
                        {"name": "EpisodeSearch", "episodeIds": [int(object_id)]}
                        if app_name == "sonarr"
                        else {"name": "MoviesSearch", "movieIds": [int(object_id)]}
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
    deadline = time.monotonic() + max(1.0, float(discovery_time_budget_sec))
    consecutive_errors = 0
    discovery_completed = True
    still_missing: set[str] = set()
    searches = 0

    for series in items:
        if not isinstance(series, dict) or not series.get("monitored", False):
            continue
        series_id = series.get("id")
        if series_id is None:
            continue
        if time.monotonic() >= deadline:
            discovery_completed = False
            result["discovery_incomplete"] = True
            break
        episodes = client.episodes(int(series_id)) if hasattr(client, "episodes") else None
        if episodes is None:
            consecutive_errors += 1
            result["errors"].append(f"episodes_unavailable:sonarr:{series_id}")
            if consecutive_errors >= max(1, int(discovery_fast_fail_errors)):
                discovery_completed = False
                result["discovery_incomplete"] = True
                result["ok"] = False
                break
            continue
        consecutive_errors = 0

        title = _safe_str(series.get("title") or f"series-{series_id}")
        s_files = _series_folder_files(str(series.get("path") or "")) if mount_ok else None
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

            allowed, reason = breaker.should_attempt(ep_key, now=now)
            if not allowed:
                if reason == "locked_out":
                    entry = breaker.export().get(ep_key) or {}
                    if not entry.get("lockout_alert_sent"):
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
                breaker.record_failure(ep_key, now=now)
                if ok:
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
                resume_ts = int(earliest + breaker.long_lockout_sec)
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
                        "title": alert_title,
                        "resume_ts": resume_ts,
                        "profile_name": p_name,
                        "tvdb_id": series.get("tvdbId"),
                    }
                )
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
        )

    result: dict[str, Any] = {
        "enabled": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "lockout_alerts": [],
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
        allowed, reason = breaker.should_attempt(key, now=now)
        if not allowed:
            if reason == "locked_out":
                entry = breaker.export().get(key) or {}
                if not entry.get("lockout_alert_sent"):
                    last_att = float(entry.get("last_attempt") or now)
                    resume_ts = int(last_att + breaker.long_lockout_sec)
                    pid = item.get("qualityProfileId")
                    p_name = _safe_str(profiles.get(int(pid), "")) if isinstance(pid, (int, float)) and not isinstance(pid, bool) else ""
                    result["lockout_alerts"].append(
                        {
                            "service": app_name,
                            "id": item_id,
                            "title": title,
                            "resume_ts": resume_ts,
                            "profile_name": p_name,
                            "tmdb_id": item.get("tmdbId"),
                            "tvdb_id": item.get("tvdbId"),
                        }
                    )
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
            breaker.record_failure(key, now=now)
            if ok:
                result["applied"].append({"service": app_name, "id": item_id, "title": title})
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


def run_favorite_sync_task(
    *,
    jellyfin: Any,
    radarr: Any,
    sonarr: Any,
    excluded_usernames: frozenset[str],
    favorite_tag: str,
    apply_actions: bool,
    remove_unfavorited: bool = False,
) -> dict[str, Any]:
    """Propagate Jellyfin user favorites as protection tags in Radarr/Sonarr (optionally bidirectional)."""
    result: dict[str, Any] = {"enabled": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "blocked": False}
    users = jellyfin.users() if jellyfin.configured else None
    if users is None:
        result["blocked"] = True
        result["reason"] = "jellyfin users unavailable"
        return result

    fav_keys: set[str] = set()
    fav_titles: set[str] = set()
    for user in users:
        if not isinstance(user, dict):
            continue
        uname = str(user.get("Name") or "").strip().lower()
        uid = str(user.get("Id") or "").strip()
        if not uid or uname in excluded_usernames:
            continue
        favs = jellyfin.user_favorites(uid)
        if not isinstance(favs, list):
            result["blocked"] = True
            result["reason"] = "jellyfin user favorites unavailable"
            return result
        for fav in favs:
            if not isinstance(fav, dict):
                continue
            fav_keys.update(_item_provider_keys(fav))
            if fav.get("Name"):
                fav_titles.add(normalize_title(str(fav["Name"])))

    if not fav_keys and not fav_titles and not remove_unfavorited:
        return result

    for app_name, client, endpoint in (
        ("radarr", radarr, "/api/v3/movie"),
        ("sonarr", sonarr, "/api/v3/series"),
    ):
        if not client.configured:
            continue
        items = client.library(endpoint)
        tag_map = client.tags()
        if items is None or tag_map is None:
            result["blocked"] = True
            result["reason"] = f"{app_name} library/tags unavailable"
            continue
        fav_tag_id = next((tid for tid, lbl in tag_map.items() if lbl.strip().lower() == favorite_tag), None)
        for item in items:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            matched = bool(_item_provider_keys(item) & fav_keys) or normalize_title(str(item.get("title") or "")) in fav_titles
            existing_tags = list(item.get("tags") or [])
            has_tag = fav_tag_id is not None and fav_tag_id in existing_tags
            title = _safe_str(item.get("title") or f"item-{item['id']}")
            if matched and not has_tag:
                result["proposals"].append({"service": app_name, "id": item["id"], "title": title, "tag": favorite_tag, "action": "add"})
                if apply_actions:
                    tid = fav_tag_id if fav_tag_id is not None else client.ensure_tag(favorite_tag)
                    if tid is None:
                        continue
                    fav_tag_id = tid
                    updated = {**item, "tags": sorted(set(existing_tags) | {tid})}
                    if client.update_item(f"{endpoint}/{item['id']}", updated):
                        result["applied"].append({"service": app_name, "id": item["id"], "title": title, "tag": favorite_tag, "action": "add"})
            elif remove_unfavorited and not matched and has_tag:
                result["proposals"].append({"service": app_name, "id": item["id"], "title": title, "tag": favorite_tag, "action": "remove"})
                if apply_actions:
                    updated = {**item, "tags": sorted(t for t in existing_tags if t != fav_tag_id)}
                    if client.update_item(f"{endpoint}/{item['id']}", updated):
                        result["applied"].append({"service": app_name, "id": item["id"], "title": title, "tag": favorite_tag, "action": "remove"})
    return result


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
    """Ensure protected/favorite, recently imported, or episode-favorited items appear in Maintainerr exclusions."""
    import datetime

    result: dict[str, Any] = {"enabled": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "blocked": False}
    if not maintainerr.configured:
        result["blocked"] = True
        result["reason"] = "maintainerr not configured"
        return result
    existing = maintainerr.exclusions()
    if existing is None:
        result["blocked"] = True
        result["reason"] = "maintainerr exclusions unavailable"
        return result

    cur_now = now if isinstance(now, datetime.datetime) else datetime.datetime.now(datetime.timezone.utc)
    if cur_now.tzinfo is None:
        cur_now = cur_now.replace(tzinfo=datetime.timezone.utc)

    # Optional episode-level favorite protection from Jellyfin
    ep_fav_series_names: set[str] = set()
    if jellyfin is not None and getattr(jellyfin, "configured", False) and hasattr(jellyfin, "user_episode_favorites"):
        jf_users = jellyfin.users()
        if isinstance(jf_users, list):
            for user in jf_users:
                if not isinstance(user, dict):
                    continue
                uname = str(user.get("Name") or "").strip().lower()
                uid = str(user.get("Id") or "").strip()
                if not uid or uname in excluded_usernames:
                    continue
                ep_favs = jellyfin.user_episode_favorites(uid) or []
                for ef in ep_favs:
                    if isinstance(ef, dict) and ef.get("SeriesName"):
                        ep_fav_series_names.add(normalize_title(str(ef["SeriesName"])))

    excluded_tmdb = {str(e.get("tmdbId")) for e in existing if isinstance(e, dict) and e.get("tmdbId")}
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
            result["reason"] = f"{app_name} library/tags unavailable"
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            labels = {tag_map.get(int(t), "").strip().lower() for t in (item.get("tags") or []) if str(t).isdigit()}
            reasons: list[str] = []
            if labels & protected_tags:
                reasons.append("protected_tag")
            if min_age_days > 0 and item.get("added"):
                added_dt = parse_iso_date(str(item["added"]))
                if added_dt != FAR_FUTURE and (cur_now - added_dt).total_seconds() < min_age_days * 86400:
                    reasons.append("import_age_grace")
            if app_name == "sonarr" and ep_fav_series_names:
                if normalize_title(str(item.get("title") or "")) in ep_fav_series_names:
                    reasons.append("episode_favorite")
            if not reasons:
                continue
            tmdb_id = item.get("tmdbId")
            if not tmdb_id or str(tmdb_id) in excluded_tmdb:
                continue
            title = _safe_str(item.get("title") or f"tmdb-{tmdb_id}")
            payload = {"tmdbId": int(tmdb_id), "type": mtype, "collectionId": None}
            result["proposals"].append({"service": app_name, "title": title, "tmdb_id": int(tmdb_id), "reasons": reasons})
            if apply_actions and maintainerr.add_exclusion(payload):
                excluded_tmdb.add(str(tmdb_id))
                result["applied"].append({"service": app_name, "title": title, "tmdb_id": int(tmdb_id), "reasons": reasons})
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
    active_terms: Optional[set[str]] = None,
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
            labels = {tag_map.get(int(t), "").strip().lower() for t in (item.get("tags") or []) if str(t).isdigit()}
            if labels & protected_tags or bool(item.get("isFavorite", False)):
                result["skipped_protected"] += 1
                continue
            ik = identity_keys(item)
            if (active_keys and (ik & active_keys)) or (fav_keys and (ik & fav_keys)):
                result["skipped_protected"] += 1
                continue
            title_raw = str(item.get("title") or "").strip()
            nt = normalize_title(title_raw)
            if not title_raw or not nt or title_counts.get((app_name, nt), 0) > 1:
                result["skipped_protected"] += 1
                continue
            if dl_terms and _matches_any_title(title_raw, dl_terms):
                result["skipped_protected"] += 1
                continue
            path = str(item.get("path") or "").strip()
            has_file = bool(item.get("hasFile", False)) if app_name == "radarr" else int((item.get("statistics") or {}).get("episodeFileCount", 0) or 0) > 0
            if not has_file or not path:
                continue
            item_path = Path(path)
            if item_path.is_symlink():
                result["skipped_protected"] += 1
                continue
            if media_base is not None and not _path_within_dir(item_path, media_base):
                result["skipped_protected"] += 1
                continue
            if item_path.exists():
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

    # Optional Seerr request reconciliation (strictly scoped to missing target tmdbId/tvdbId)
    matched_requests: list[tuple[int | str, str]] = []
    if sync_seerr_requests and seerr is not None and getattr(seerr, "configured", False):
        if not isinstance(seerr_requests, list):
            result.update({"ok": False, "blocked": True, "reason": "seerr requests unavailable (fail-closed)", "dry_run": True})
        else:
            target_tmdb = {str(it.get("tmdbId")) for _a, _c, _e, it, _t, _d in pending_targets if it.get("tmdbId")}
            target_tvdb = {str(it.get("tvdbId")) for _a, _c, _e, it, _t, _d in pending_targets if it.get("tvdbId")}
            for req in seerr_requests:
                if not isinstance(req, dict) or req.get("id") is None:
                    continue
                media = req.get("media") if isinstance(req.get("media"), dict) else {}
                req_tmdb = str(media.get("tmdbId") or "")
                req_tvdb = str(media.get("tvdbId") or "")
                if (req_tmdb and req_tmdb in target_tmdb) or (req_tvdb and req_tvdb in target_tvdb):
                    rid = req["id"]
                    reason = "matching_missing_library_item"
                    result["request_proposals"].append({"service": "seerr", "request_id": rid, "reason": reason})
                    matched_requests.append((rid, reason))

    # Bind plan_sha256 to exact targets, paths, IDs, actions, and matched request IDs
    hash_entries = [
        {**prop, "matched_request_ids": sorted(str(r) for r, _ in matched_requests)}
        for prop in result["proposals"]
    ]
    result["plan_sha256"] = _canonical_plan_hash(hash_entries) if hash_entries else ""
    ts = now if now > 0 else time.time()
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
        if Path(str(item.get("path") or "")).exists():
            result["errors"].append(f"path_reappeared_before_delete:{app_name}:{item.get('id')}")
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
            if (live_labels & protected_tags) or str(match.get("path") or "") != str(item.get("path") or ""):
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
    requests_complete: bool = False,
) -> dict[str, Any]:
    """Propose or apply retries on failed Seerr requests within retry budget."""
    result: dict[str, Any] = {
        "enabled": True,
        "dry_run": not apply_actions,
        "proposals": [],
        "applied": [],
        "lockout_alerts": [],
        "blocked": False,
    }
    if requests is None:
        result["blocked"] = True
        result["reason"] = "seerr requests unavailable"
        return result

    cur_dt = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
    active_failed_keys: set[str] = set()

    for req in requests:
        if not isinstance(req, dict):
            continue
        # Seerr status 4 = FAILED
        if int(req.get("status", 0) or 0) != 4:
            continue
        rid = req.get("id")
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

        allowed, reason = breaker.should_attempt(key, now=now)
        if not allowed:
            if reason == "locked_out" and not is_ancient:
                entry = breaker.export().get(key) or {}
                if not entry.get("lockout_alert_sent"):
                    by = req.get("requestedBy") if isinstance(req.get("requestedBy"), dict) else {}
                    req_name = _safe_str(by.get("displayName") or by.get("username") or "") if show_requester else ""
                    result["lockout_alerts"].append(
                        {
                            "service": "seerr",
                            "request_id": rid,
                            "media_type": _safe_str(req.get("type") or "media"),
                            "retries": int(entry.get("retries") or breaker.max_retries),
                            "requester_name": req_name,
                        }
                    )
                    breaker.mark_lockout_alert_sent(key)
            continue
        if is_ancient:
            continue
        result["proposals"].append({"service": "seerr", "request_id": rid, "action": "retry"})
        if apply_actions:
            if hasattr(seerr, "retry_request_result"):
                resp = seerr.retry_request_result(rid)
                ok = resp is not None
                recovered = isinstance(resp, dict) and resp.get("status") in (2, 3, 5)
            else:
                ok = bool(seerr.retry_request(rid))
                recovered = False
            if recovered:
                breaker.record_success(key)
            else:
                breaker.record_failure(key, now=now)
            if ok:
                result["applied"].append({"service": "seerr", "request_id": rid, "action": "retry", "recovered": recovered})

    if requests_complete:
        for key in list(breaker.export()):
            if key.startswith("seerr_retry:") and key not in active_failed_keys:
                breaker.record_success(key)
    return result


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
) -> None:
    if not getattr(sab, "configured", False) or sab_slots is None:
        return
    if library_movies is None or library_series is None or active_download_ids is None:
        return
    valid_titles: set[str] = set()
    for item in [*library_movies, *library_series]:
        if isinstance(item, dict):
            valid_titles.update(series_aliases(item))
    seen = seen_obfuscated_zombies if seen_obfuscated_zombies is not None else set()
    current_nzos = {str(s["nzo_id"]) for s in sab_slots if isinstance(s, dict) and s.get("nzo_id")}
    seen.intersection_update(current_nzos)

    for slot in sab_slots:
        if not isinstance(slot, dict):
            continue
        nzo = str(slot.get("nzo_id") or "")
        filename = str(slot.get("filename") or "")
        status = str(slot.get("status") or "").lower()
        if not nzo or nzo in active_download_ids or is_sab_processing_status(status):
            seen.discard(nzo)
            continue
        if any(matches_title(t, filename) for t in valid_titles):
            seen.discard(nzo)
            continue
        stem = os.path.splitext(filename.strip())[0]
        if RE_OBFUSCATED_NAME.match(stem) and nzo not in seen:
            seen.add(nzo)
            continue
        seen.discard(nzo)
        result["proposals"].append({"kind": "sab_zombie", "nzo_id": nzo, "path": sanitize_text(filename)})
        if apply_actions:
            if sab.delete_queue_item(nzo, del_files=False):
                result["applied"].append({"kind": "sab_zombie", "nzo_id": nzo, "path": sanitize_text(filename)})
            else:
                result["errors"].append(f"sab_zombie_delete_failed:{nzo}")
                result["ok"] = False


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
    seen_obfuscated_zombies: Optional[set[str]] = None,
    cleanup_zombie_slots: bool = False,
) -> dict[str, Any]:
    """Find stale orphaned completed (and optional incomplete) staging folders; fail-closed."""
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

    if cleanup_zombie_slots and sab is not None:
        _delete_zombie_sab_slots(
            sab=sab,
            sab_slots=sab_slots,
            library_movies=library_movies,
            library_series=library_series,
            active_download_ids=active_download_ids,
            seen_obfuscated_zombies=seen_obfuscated_zombies,
            apply_actions=apply_actions,
            result=result,
        )

    targets: list[tuple[str, str, float]] = []
    if downloads_dir:
        targets.append(("complete", downloads_dir, max_age_hours))
    if incomplete_dir:
        targets.append(("incomplete", incomplete_dir, incomplete_max_age_hours))

    # Validate all configured directories fail-closed before deleting anything
    validated: list[tuple[str, Path, int, float]] = []
    for kind, raw_dir, age_hours in targets:
        base = Path(raw_dir)
        if not base.is_dir() or base.is_symlink():
            result.update({"ok": False, "blocked": True, "reason": f"{kind}_dir missing or symlink"})
            return result
        try:
            base_resolved = base.resolve()
            base_dev = os.stat(base_resolved).st_dev
        except OSError:
            result.update({"ok": False, "blocked": True, "reason": f"{kind}_dir unreadable"})
            return result
        validated.append((kind, base_resolved, base_dev, max(1.0, float(age_hours)) * 3600.0))

    episodes_cache: dict[Any, list[dict[str, Any]]] = {}

    def _classify_complete_reason(entry: Path, resolved: Path, age: float, default_age_sec: float, category: str) -> Optional[str]:
        if not tiered_ages:
            return "orphan_timeout" if age >= default_age_sec else None
        if entry.name.startswith(TEMP_CLEANUP_PREFIXES):
            return "temp_prefix" if age >= min(default_age_sec, 2 * 3600.0) else None
        if not folder_has_videos(str(resolved)):
            return "no_video_files" if age >= min(default_age_sec, 24 * 3600.0) else None
        if RE_NUMERIC_DUP_SUFFIX.search(entry.name) and age >= min(default_age_sec, 6 * 3600.0):
            return "numeric_dup_suffix"
        in_library = False
        if age >= min(default_age_sec, 24 * 3600.0):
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
                    for ser in matched_series:
                        sid = ser.get("id")
                        if sid is None or episodes_loader is None:
                            continue
                        if sid not in episodes_cache:
                            loaded = episodes_loader(sid)
                            episodes_cache[sid] = loaded if isinstance(loaded, list) else []
                        if any(
                            ep.get("seasonNumber") == s_num and ep.get("episodeNumber") == e_num and ep.get("hasFile")
                            for ep in episodes_cache[sid]
                            if isinstance(ep, dict)
                        ):
                            in_library = True
                            break
        if in_library:
            return "already_imported"
        return "orphan_timeout" if age >= default_age_sec else None

    guard_failed = False
    for kind, base_resolved, base_dev, min_age_sec in validated:
        if guard_failed:
            break
        scan_buckets: list[tuple[str, Path]] = []
        if kind == "complete":
            for entry in sorted(base_resolved.iterdir()):
                if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                    continue
                if entry.name.lower() in CLEANUP_CATEGORIES:
                    # Never delete category root folders (movies/tv); inspect their children instead.
                    cat_resolved = entry.resolve()
                    if base_resolved in cat_resolved.parents:
                        scan_buckets.append((entry.name.lower(), cat_resolved))
                    continue
                scan_buckets.append(("", entry))
        else:
            for entry in sorted(base_resolved.iterdir()):
                scan_buckets.append(("", entry))

        entries_to_check: list[tuple[str, Path]] = []
        for cat, target in scan_buckets:
            if cat:
                try:
                    for child in sorted(target.iterdir()):
                        entries_to_check.append((cat, child))
                except OSError as exc:
                    result["errors"].append(f"listdir_failed:{kind}:{cat}:{type(exc).__name__}")
                    result["ok"] = False
            else:
                entries_to_check.append((cat, target))

        for cat, entry in entries_to_check:
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                continue
            try:
                resolved = entry.resolve()
                if base_resolved not in resolved.parents:
                    continue
                st = entry.stat(follow_symlinks=False)
                if st.st_dev != base_dev:
                    continue
                age = now - latest_mtime(str(resolved))
            except OSError as exc:
                result["errors"].append(f"stat_failed:{kind}:{sanitize_text(entry.name)}:{type(exc).__name__}")
                result["ok"] = False
                continue
            if _path_is_referenced(str(entry), active_paths) or _path_is_referenced(str(resolved), active_paths):
                continue
            if active_titles and _matches_any_title(entry.name, active_titles):
                continue
            if _is_integrity_blocked(str(entry)):
                continue
            if kind == "complete":
                reason = _classify_complete_reason(entry, resolved, age, min_age_sec, cat)
                if not reason:
                    continue
            else:
                if age < min_age_sec:
                    continue
                reason = "incomplete_timeout"
            result["proposals"].append({"kind": kind, "path": entry.name, "reason": reason, "age_hours": round(age / 3600.0, 1)})
            if apply_actions:
                if guard is not None:
                    g_ok, _g_errs = guard.verify_integrity()
                    if not g_ok:
                        result["errors"].append(f"jit_mount_failed:{kind}:{sanitize_text(entry.name)}")
                        result["blocked"] = True
                        result["ok"] = False
                        guard_failed = True
                        break
                try:
                    shutil.rmtree(resolved)
                    result["applied"].append({"kind": kind, "path": entry.name, "reason": reason})
                except OSError as exc:
                    result["errors"].append(f"rmtree_failed:{kind}:{sanitize_text(entry.name)}:{type(exc).__name__}")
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
) -> dict[str, Any]:
    """Read-only monitor emitting one-time alerts for released, unqueued monitored missing movies past grace period."""
    import datetime

    result: dict[str, Any] = {"enabled": True, "dry_run": True, "proposals": [], "applied": [], "alerts": [], "blocked": False}
    if movies is None:
        result["blocked"] = True
        result["reason"] = "radarr library unavailable"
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
        ep_num = ep_map.get(nzo_id) or (se[1] if se is not None else None)
        season_num = se[0] if se is not None else 0
        if ep_num is None or se is None:
            continue
        norm_base = normalize_title(extract_canonical_title(fname))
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
            if not out_path.is_symlink() and _path_within_dir(out_path, base_resolved) and not _is_integrity_blocked(out_raw):
                try:
                    if path_exists_safe(out_raw) and not is_dir_empty_safe(out_raw) and os.stat(out_path.resolve()).st_dev == base_dev:
                        path_ok = True
                except OSError:
                    path_ok = False
            elif _is_integrity_blocked(out_raw):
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
            if cand_path.is_symlink() or not _path_within_dir(cand_path, base_resolved):
                continue
            if _is_integrity_blocked(str(cand_path)):
                continue
            if is_junk_path(str(cand_path)):
                continue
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
                    v_ok, _v_reason = validate_video_file(
                        str(cand_path),
                        media_type=mtype,
                        expected_runtime_min=int(exp_rt) if exp_rt else None,
                        min_movie_bytes=int(max(1.0, float(min_size_mb)) * 1024 * 1024),
                        min_episode_bytes=min_bytes,
                        require_ffprobe=require_ffprobe,
                    )
                    if not v_ok:
                        continue
            if int(cand.get("size") or 0) < min_bytes:
                continue
            if cand.get("rejections"):
                continue
            if app_name == "radarr" and not cand.get("movie"):
                continue
            if app_name == "sonarr" and not cand.get("series"):
                continue
            valid_files.append(cand)
        if len(valid_files) != 1:
            continue
        picked = valid_files[0]
        picked_path = str(picked["path"])
        if claims is not None and not claims.claim(picked_path, now=cur_now):
            continue
        payload_file: dict[str, Any] = {
            "path": picked_path,
            "folderName": str(picked.get("folderName") or out_path.name),
            "quality": picked.get("quality") or {},
            "languages": picked.get("languages") or [],
            "importMode": "auto",
        }
        dl_id = rec.get("downloadId") or picked.get("downloadId")
        if dl_id:
            payload_file["downloadId"] = dl_id
        target_movie_id = 0
        target_ep_id = 0
        if app_name == "radarr":
            target_movie_id = int((picked.get("movie") or {}).get("id") or 0)
            if not target_movie_id:
                if claims is not None:
                    claims.release(picked_path)
                continue
            payload_file["movieId"] = target_movie_id
        else:
            sid = int((picked.get("series") or {}).get("id") or 0)
            ep_ids = [int(e["id"]) for e in (picked.get("episodes") or []) if isinstance(e, dict) and e.get("id")]
            if not sid or not ep_ids:
                if claims is not None:
                    claims.release(picked_path)
                continue
            target_ep_id = ep_ids[0]
            payload_file["seriesId"] = sid
            payload_file["episodeIds"] = ep_ids
        cmd = {"name": "ManualImport", "files": [payload_file]}
        result["proposals"].append({"service": app_name, "title": title, "path": sanitize_text(picked_path)})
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
                        "paths": [picked_path],
                    }
            else:
                if claims is not None:
                    claims.release(picked_path)
                result["errors"].append(f"manual_import_cmd_failed:{app_name}")
                result["ok"] = False
        elif claims is not None:
            claims.release(picked_path)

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

    for entry in sorted(base_resolved.iterdir()):
        if entry.name.startswith(".") or entry.name.startswith(TEMP_CLEANUP_PREFIXES) or entry.is_symlink() or not entry.is_dir():
            continue
        if not _path_within_dir(entry, base_resolved):
            continue
        if _is_integrity_blocked(str(entry)):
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
        valid_files: list[dict[str, Any]] = []
        for cand in cands:
            if not isinstance(cand, dict) or not cand.get("path"):
                continue
            cp = Path(str(cand["path"]))
            if cp.is_symlink() or not _path_within_dir(cp, entry.resolve()):
                continue
            if _is_integrity_blocked(str(cp)) or is_junk_path(str(cp)):
                continue
            if cand.get("downloadId") and str(cand["downloadId"]) in dl_ids:
                continue
            norm_cp = os.path.normpath(str(cp))
            if recent_imports is not None and norm_cp in recent_imports:
                continue
            if claims is not None and claims.is_claimed(norm_cp, now=now):
                continue
            if cp.exists():
                try:
                    if not cp.is_file() or os.stat(cp.resolve()).st_dev != base_dev:
                        continue
                except OSError:
                    continue
                if validate_media_files:
                    exp_rt = target.get("runtime")
                    v_ok, _v_reason = validate_video_file(
                        str(cp),
                        media_type=media_type,
                        expected_runtime_min=int(exp_rt) if exp_rt else None,
                        min_movie_bytes=int(max(1.0, float(min_size_mb)) * 1024 * 1024),
                        min_episode_bytes=min_bytes,
                        require_ffprobe=require_ffprobe,
                    )
                    if not v_ok:
                        continue
            if int(cand.get("size") or 0) < min_bytes or cand.get("rejections"):
                continue
            valid_files.append(cand)
        if len(valid_files) != 1:
            continue
        picked = valid_files[0]
        picked_path = str(picked["path"])
        norm_picked = os.path.normpath(picked_path)
        payload_file: dict[str, Any] = {
            "path": picked_path,
            "folderName": str(picked.get("folderName") or entry.name),
            "quality": picked.get("quality") or {},
            "languages": picked.get("languages") or [],
            "importMode": "auto",
        }
        if picked.get("downloadId"):
            payload_file["downloadId"] = picked["downloadId"]
        if app_name == "radarr":
            tid = int(target.get("id") or 0)
            if not tid:
                continue
            payload_file["movieId"] = tid
        else:
            sid = int(target.get("id") or 0)
            ep_ids = [int(e["id"]) for e in (picked.get("episodes") or []) if isinstance(e, dict) and e.get("id")]
            if not sid:
                continue
            if hasattr(client, "episodes"):
                real_eps = client.episodes(sid)
                if real_eps is None:
                    result["errors"].append(f"orphan_episodes_unavailable:{app_name}:{sid}")
                    result["ok"] = False
                    continue
                valid_ep_ids = {int(e["id"]) for e in real_eps if isinstance(e, dict) and e.get("id")}
                if ep_ids:
                    ep_ids = [eid for eid in ep_ids if eid in valid_ep_ids]
                else:
                    parsed = season_episode_from_text(picked_path)
                    if parsed:
                        matched_id = next(
                            (
                                int(e["id"]) for e in real_eps
                                if isinstance(e, dict)
                                and e.get("seasonNumber") == parsed[0]
                                and e.get("episodeNumber") == parsed[1]
                                and e.get("id")
                            ),
                            0,
                        )
                        if matched_id:
                            ep_ids = [matched_id]
            if not ep_ids:
                continue
            payload_file["seriesId"] = sid
            payload_file["episodeIds"] = ep_ids

        if claims is not None and not claims.claim(picked_path, now=now):
            continue
        title = _safe_str(target.get("title") or entry.name)
        result["proposals"].append({"service": app_name, "title": title, "folder": sanitize_text(entry.name)})
        if apply_actions:
            if client.post_command({"name": "ManualImport", "files": [payload_file]}):
                result["applied"].append({"service": app_name, "title": title, "folder": sanitize_text(entry.name)})
                if recent_imports is not None:
                    recent_imports[norm_picked] = now
            else:
                if claims is not None:
                    claims.release(picked_path)
                result["errors"].append(f"orphan_manual_import_cmd_failed:{app_name}")
                result["ok"] = False
        elif claims is not None:
            claims.release(picked_path)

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
    result: dict[str, Any] = {"enabled": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "errors": [], "blocked": False}
    if not getattr(sab, "configured", False) or not isinstance(misc_cfg, dict):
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
