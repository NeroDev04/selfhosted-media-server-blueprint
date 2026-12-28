"""Event-/state-based one-time Jellyfin library initialization after the first real import.

Background (Jellyfin 12.4.0 on local ext4):
  Empty movie/TV libraries do not receive inotify watches on their initial scan even
  when ``EnableRealtimeMonitor=true``, and ``POST /Library/Media/Updated`` (204) does
  not wake an unwatched empty library. A single ``POST /Library/Refresh`` AFTER the
  first real imported media file is present registers the missing directory watches
  so subsequent imports are picked up automatically by ``LibraryMonitor``.

Safety guarantees:
  - No daemon, no periodic full-library scan loop, no scan per download progress tick.
  - Triggers ONLY when ALL preconditions hold (fail-closed):
      1. StorageGuard healthy (``mount_ok=True`` and ``scan_guard_blocked=False``).
      2. Relevant Jellyfin library (``movies`` / ``tvshows``) has
         ``EnableRealtimeMonitor=true`` (libraries with monitoring off, e.g. NFS/SMB,
         are never auto-refreshed).
      3. Per-library item count is confirmed ``0`` (via ``ParentId``, never global).
      4. At least one real, non-sample, non-staging imported file from Radarr/Sonarr
         maps unambiguously under that library's ``Locations`` (and exists on disk when
         ``file_exists_fn`` is supplied).
      5. No ``RefreshLibrary`` scheduled task is currently running.
  - Coalesces multiple empty candidate libraries into ONE ``POST /Library/Refresh``.
  - HTTP 204 is NOT treated as completion: tracks ``pending_verify`` and verifies
    via per-library ``TotalRecordCount > 0`` or task completion, with bounded backoff
    and an ``exhausted`` cap (no endless retry loops).
  - Persistent per-``(server_id, library_id, generation)`` deduplication inside
    ``media_sync_state.json`` (mode 0600, zero secrets).
  - Dry-run leaves state and Jellyfin completely untouched.
"""

from __future__ import annotations

import copy
import posixpath
import re
import time
from typing import Any, Callable, Optional

DEFAULT_VERIFY_TIMEOUT_SEC = 180.0
DEFAULT_BACKOFF_SCHEDULE_SEC: tuple[float, ...] = (120.0, 300.0, 900.0)
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_GLOBAL_COOLDOWN_SEC = 30.0

_RE_SAMPLE_TOKEN = re.compile(r"(?:^|[._\s/-])sample(?:[._\s/-]|$)", re.IGNORECASE)
_STAGING_MARKERS = ("/usenet/", "/incomplete/", "/complete/")
_TEMP_SUFFIXES = (".part", ".!qb", ".tmp", ".media_integrity_blocked")


def default_first_import_scan_state() -> dict[str, Any]:
    return {
        "version": 1,
        "libraries": {},
        "last_global_refresh_at": 0.0,
        "last_global_batch_id": "",
    }


def _ensure_state(raw: Any) -> dict[str, Any]:
    st = default_first_import_scan_state()
    if isinstance(raw, dict):
        if isinstance(raw.get("libraries"), dict):
            st["libraries"] = {
                str(k): dict(v) for k, v in raw["libraries"].items() if isinstance(v, dict)
            }
        try:
            st["last_global_refresh_at"] = float(raw.get("last_global_refresh_at") or 0.0)
        except (TypeError, ValueError):
            st["last_global_refresh_at"] = 0.0
        st["last_global_batch_id"] = str(raw.get("last_global_batch_id") or "")
    return st


def _normalize_posix_path(raw: str) -> str:
    val = str(raw or "").strip()
    if not val or "\x00" in val or "\\" in val or not val.startswith("/"):
        return ""
    norm = posixpath.normpath(val)
    if norm == ".." or "/../" in norm or norm.endswith("/.."):
        return ""
    return norm


def _path_under_location(file_path: str, location: str) -> bool:
    fp = _normalize_posix_path(file_path)
    loc = _normalize_posix_path(location)
    if not fp or not loc:
        return False
    if loc == "/":
        return False
    return fp == loc or fp.startswith(loc + "/")


def _is_eligible_media_file(path: str, size_bytes: Any) -> bool:
    fp = _normalize_posix_path(path)
    if not fp:
        return False
    try:
        sz = int(size_bytes or 0)
    except (TypeError, ValueError):
        return False
    if sz <= 0:
        return False
    low = fp.lower()
    if low.endswith(_TEMP_SUFFIXES):
        return False
    if any(marker in low for marker in _STAGING_MARKERS):
        return False
    base = posixpath.basename(fp)
    if _RE_SAMPLE_TOKEN.search(base):
        return False
    parent_name = posixpath.basename(posixpath.dirname(fp))
    if parent_name.lower() == "sample":
        return False
    return True


def _is_refresh_task_running(tasks: list[dict[str, Any]]) -> bool:
    for t in tasks:
        if not isinstance(t, dict):
            continue
        key = str(t.get("Key") or "")
        name = str(t.get("Name") or "")
        if key == "RefreshLibrary" or "Scan Media Library" in name:
            if str(t.get("State") or "").strip().lower() == "running":
                return True
    return False


def _entry_for(
    libs_state: dict[str, Any],
    *,
    server_id: str,
    lib_id: str,
    lib_name: str,
    ctype: str,
) -> dict[str, Any]:
    key = f"{server_id}:{lib_id}"
    cur = libs_state.get(key)
    if not isinstance(cur, dict):
        cur = {
            "server_id": server_id,
            "library_id": lib_id,
            "library_name": lib_name,
            "collection_type": ctype,
            "generation": 1,
            "status": "idle",
            "attempts": 0,
            "triggered_at": 0.0,
            "next_retry_at": 0.0,
            "scan_started_seen": False,
            "last_batch_id": "",
            "last_error": "",
            "last_verified_at": 0.0,
            "verified_count": 0,
        }
        libs_state[key] = cur
    else:
        cur["library_name"] = lib_name
        cur["collection_type"] = ctype
    return cur


def _count_matching_movie_files(
    movies: list[dict[str, Any]],
    locations: list[str],
    *,
    file_exists_fn: Optional[Callable[[str], bool]] = None,
) -> int:
    matched = 0
    for rec in movies:
        if not isinstance(rec, dict):
            continue
        mfile = rec.get("movieFile")
        if not isinstance(mfile, dict):
            continue
        if rec.get("hasFile") is False:
            continue
        fp = str(mfile.get("path") or "").strip()
        if not fp:
            rel = str(mfile.get("relativePath") or "").strip()
            parent = str(rec.get("path") or "").strip()
            if rel and parent:
                fp = posixpath.join(parent, rel)
        if not _is_eligible_media_file(fp, mfile.get("size")):
            continue
        if not any(_path_under_location(fp, loc) for loc in locations):
            continue
        if file_exists_fn is not None and not file_exists_fn(fp):
            continue
        matched += 1
    return matched


def _count_matching_episode_files(
    sonarr: Any,
    series_list: list[dict[str, Any]],
    locations: list[str],
    *,
    file_exists_fn: Optional[Callable[[str], bool]] = None,
) -> Optional[int]:
    matched = 0
    for ser in series_list:
        if not isinstance(ser, dict):
            continue
        sid = ser.get("id")
        if sid is None:
            continue
        stats = ser.get("statistics") if isinstance(ser.get("statistics"), dict) else {}
        ep_count = int(stats.get("episodeFileCount") or 0)
        if ep_count <= 0:
            continue
        s_path = str(ser.get("path") or "").strip()
        if s_path and not any(_path_under_location(s_path, loc) for loc in locations):
            continue
        ep_files = sonarr.episode_files(sid)
        if ep_files is None:
            return None
        for ef in ep_files:
            if not isinstance(ef, dict):
                continue
            fp = str(ef.get("path") or "").strip()
            if not fp:
                rel = str(ef.get("relativePath") or "").strip()
                if rel and s_path:
                    fp = posixpath.join(s_path, rel)
            if not _is_eligible_media_file(fp, ef.get("size")):
                continue
            if not any(_path_under_location(fp, loc) for loc in locations):
                continue
            if file_exists_fn is not None and not file_exists_fn(fp):
                continue
            matched += 1
    return matched


def summarize_first_import_scan_for_doctor(raw_state: Any) -> dict[str, Any]:
    """Read-only summary of persisted first-import scan state for Doctor (no secrets/paths)."""
    st = _ensure_state(raw_state)
    libs_out: list[dict[str, Any]] = []
    pending = 0
    backoff = 0
    exhausted = 0
    verified = 0
    for rec in st["libraries"].values():
        status = str(rec.get("status") or "idle")
        if status == "pending_verify":
            pending += 1
        elif status == "backoff":
            backoff += 1
        elif status == "exhausted":
            exhausted += 1
        elif status == "verified":
            verified += 1
        libs_out.append(
            {
                "library_name": str(rec.get("library_name") or "(unnamed)"),
                "collection_type": str(rec.get("collection_type") or "unknown"),
                "status": status,
                "generation": int(rec.get("generation") or 1),
                "attempts": int(rec.get("attempts") or 0),
                "last_error": str(rec.get("last_error") or ""),
            }
        )
    overall = "ok"
    if exhausted > 0:
        overall = "exhausted"
    elif backoff > 0:
        overall = "backoff"
    elif pending > 0:
        overall = "pending_verify"
    return {
        "status": overall,
        "pending_count": pending,
        "backoff_count": backoff,
        "exhausted_count": exhausted,
        "verified_count": verified,
        "libraries": sorted(libs_out, key=lambda x: (x["collection_type"], x["library_name"])),
    }


def run_first_import_scan_task(
    *,
    jellyfin: Any,
    radarr: Any,
    sonarr: Any,
    state: dict[str, Any],
    enabled: bool = True,
    mount_ok: bool = False,
    scan_guard_blocked: bool = False,
    apply_actions: bool = False,
    file_exists_fn: Optional[Callable[[str], bool]] = None,
    persist_fn: Optional[Callable[[], Any]] = None,
    now: Optional[float] = None,
    verify_timeout_sec: float = DEFAULT_VERIFY_TIMEOUT_SEC,
    backoff_schedule_sec: tuple[float, ...] = DEFAULT_BACKOFF_SCHEDULE_SEC,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    global_cooldown_sec: float = DEFAULT_GLOBAL_COOLDOWN_SEC,
) -> dict[str, Any]:
    """Run one safe, coalesced, state-tracked first-import scan evaluation cycle."""
    now_ts = float(now if now is not None else time.time())
    res: dict[str, Any] = {
        "status": "idle",
        "dry_run": not apply_actions,
        "refreshed": False,
        "planned_libraries": [],
        "refreshed_libraries": [],
        "verified_libraries": [],
        "skipped": [],
        "warnings": [],
    }
    if not enabled:
        res["status"] = "disabled"
        return res
    if not mount_ok or scan_guard_blocked:
        res["status"] = "blocked_storage"
        return res
    if jellyfin is None or not getattr(jellyfin, "configured", False):
        res["status"] = "skipped_no_jellyfin"
        return res
    has_radarr = radarr is not None and bool(getattr(radarr, "configured", False))
    has_sonarr = sonarr is not None and bool(getattr(sonarr, "configured", False))
    if not (has_radarr or has_sonarr):
        res["status"] = "skipped_no_arr"
        return res

    # Operate on a copy in dry-run mode so caller state is never mutated.
    work_state = _ensure_state(state) if apply_actions else _ensure_state(copy.deepcopy(state))
    state_changed = False

    def _sync_back() -> None:
        if apply_actions and state_changed:
            state.clear()
            state.update(work_state)
            if persist_fn is not None:
                persist_fn()

    sys_info = jellyfin.system_info()
    server_id = str((sys_info or {}).get("Id") or "").strip() if isinstance(sys_info, dict) else ""
    if not server_id:
        res["status"] = "api_error"
        res["warnings"].append("first_import_scan: jellyfin /System/Info unavailable")
        return res

    folders = jellyfin.virtual_folders()
    if folders is None:
        res["status"] = "api_error"
        res["warnings"].append("first_import_scan: jellyfin /Library/VirtualFolders unavailable")
        return res

    tasks = jellyfin.scheduled_tasks()
    if tasks is None:
        res["status"] = "api_error"
        res["warnings"].append("first_import_scan: jellyfin /ScheduledTasks unavailable")
        return res

    scan_running = _is_refresh_task_running(tasks)
    libs_state = work_state["libraries"]

    movies_cache: Optional[list[dict[str, Any]]] = None
    movies_fetched = False
    series_cache: Optional[list[dict[str, Any]]] = None
    series_fetched = False

    candidates: list[dict[str, Any]] = []
    for raw in folders:
        if not isinstance(raw, dict):
            continue
        ctype = str(raw.get("CollectionType") or "").strip().lower()
        if ctype not in ("movies", "tvshows"):
            continue
        lib_id = str(raw.get("ItemId") or raw.get("Id") or "").strip()
        lib_name = str(raw.get("Name") or "").strip() or ctype
        raw_locs = raw.get("Locations")
        locations = [_normalize_posix_path(str(x)) for x in (raw_locs if isinstance(raw_locs, list) else [])]
        locations = [x for x in locations if x]
        if not lib_id or not locations:
            res["skipped"].append({"library": lib_name, "reason": "missing_id_or_locations"})
            continue
        opts = raw.get("LibraryOptions")
        if not isinstance(opts, dict) or opts.get("EnableRealtimeMonitor") is not True:
            reason = "monitor_disabled" if isinstance(opts, dict) and opts.get("EnableRealtimeMonitor") is False else "monitor_unknown"
            res["skipped"].append({"library": lib_name, "reason": reason})
            continue

        item_type = "Movie" if ctype == "movies" else "Episode"
        count = jellyfin.library_item_count(lib_id, item_types=item_type)
        if count is None:
            res["warnings"].append(f"first_import_scan: item count unavailable for library '{lib_name}'")
            res["skipped"].append({"library": lib_name, "reason": "count_unavailable"})
            continue

        entry = _entry_for(libs_state, server_id=server_id, lib_id=lib_id, lib_name=lib_name, ctype=ctype)
        prev_status = str(entry.get("status") or "idle")

        if count > 0:
            if prev_status != "verified" or int(entry.get("attempts") or 0) != 0:
                if prev_status in ("pending_verify", "backoff", "exhausted"):
                    res["verified_libraries"].append(lib_name)
                entry["status"] = "verified"
                entry["verified_count"] = count
                entry["last_verified_at"] = now_ts
                entry["attempts"] = 0
                entry["next_retry_at"] = 0.0
                entry["scan_started_seen"] = False
                entry["last_error"] = ""
                state_changed = True
            res["skipped"].append({"library": lib_name, "reason": "already_populated"})
            continue

        # Library reports 0 items (per-library ParentId count).
        if prev_status == "pending_verify":
            if scan_running:
                if not entry.get("scan_started_seen"):
                    entry["scan_started_seen"] = True
                    state_changed = True
                res["skipped"].append({"library": lib_name, "reason": "pending_scan_running"})
                continue
            elapsed = now_ts - float(entry.get("triggered_at") or 0.0)
            if elapsed >= verify_timeout_sec or bool(entry.get("scan_started_seen")):
                attempts = int(entry.get("attempts") or 1)
                if attempts >= max_attempts:
                    entry["status"] = "exhausted"
                    entry["last_error"] = f"still empty after {attempts} refresh attempt(s)"
                    res["warnings"].append(
                        f"first_import_scan: library '{lib_name}' remained empty after {attempts} attempt(s); manual check required"
                    )
                else:
                    idx = min(max(attempts - 1, 0), len(backoff_schedule_sec) - 1)
                    wait_s = float(backoff_schedule_sec[idx])
                    entry["status"] = "backoff"
                    entry["next_retry_at"] = now_ts + wait_s
                    entry["last_error"] = f"still empty after attempt {attempts}/{max_attempts}"
                    res["warnings"].append(
                        f"first_import_scan: library '{lib_name}' still empty after refresh attempt {attempts}/{max_attempts}; backing off {int(wait_s)}s"
                    )
                entry["scan_started_seen"] = False
                state_changed = True
                res["skipped"].append({"library": lib_name, "reason": entry["status"]})
            else:
                res["skipped"].append({"library": lib_name, "reason": "pending_verify"})
            continue

        if prev_status == "exhausted":
            res["skipped"].append({"library": lib_name, "reason": "exhausted"})
            continue

        if prev_status == "backoff" and now_ts < float(entry.get("next_retry_at") or 0.0):
            res["skipped"].append({"library": lib_name, "reason": "backoff"})
            continue

        # Check for real, accessible imported files mapped strictly under this library's Locations.
        if ctype == "movies":
            if not has_radarr:
                res["skipped"].append({"library": lib_name, "reason": "radarr_unconfigured"})
                continue
            if not movies_fetched:
                movies_cache = radarr.library("/api/v3/movie")
                movies_fetched = True
            if movies_cache is None:
                res["warnings"].append(f"first_import_scan: radarr library unavailable for '{lib_name}'")
                res["skipped"].append({"library": lib_name, "reason": "arr_unavailable"})
                continue
            matched = _count_matching_movie_files(movies_cache, locations, file_exists_fn=file_exists_fn)
        else:
            if not has_sonarr:
                res["skipped"].append({"library": lib_name, "reason": "sonarr_unconfigured"})
                continue
            if not series_fetched:
                series_cache = sonarr.library("/api/v3/series")
                series_fetched = True
            if series_cache is None:
                res["warnings"].append(f"first_import_scan: sonarr library unavailable for '{lib_name}'")
                res["skipped"].append({"library": lib_name, "reason": "arr_unavailable"})
                continue
            matched_opt = _count_matching_episode_files(sonarr, series_cache, locations, file_exists_fn=file_exists_fn)
            if matched_opt is None:
                res["warnings"].append(f"first_import_scan: sonarr episode files unavailable for '{lib_name}'")
                res["skipped"].append({"library": lib_name, "reason": "arr_unavailable"})
                continue
            matched = matched_opt

        if matched <= 0:
            # Post-retention empty library: re-arm generation safely with zero scans while empty.
            if prev_status == "verified":
                entry["generation"] = int(entry.get("generation") or 1) + 1
                entry["status"] = "idle"
                entry["attempts"] = 0
                entry["next_retry_at"] = 0.0
                entry["scan_started_seen"] = False
                entry["last_error"] = ""
                entry["verified_count"] = 0
                state_changed = True
            res["skipped"].append({"library": lib_name, "reason": "no_imported_files"})
            continue

        if prev_status == "verified":
            entry["generation"] = int(entry.get("generation") or 1) + 1
            entry["attempts"] = 0
            entry["next_retry_at"] = 0.0
            entry["scan_started_seen"] = False
            entry["last_error"] = ""
            entry["verified_count"] = 0
            state_changed = True

        candidates.append({"entry": entry, "name": lib_name, "type": ctype, "matched_files": matched})

    if not candidates:
        _sync_back()
        if res["verified_libraries"]:
            res["status"] = "verified"
        return res

    if scan_running:
        _sync_back()
        res["status"] = "deferred_scan_running"
        res["planned_libraries"] = [c["name"] for c in candidates]
        return res

    if not apply_actions:
        res["status"] = "planned"
        res["planned_libraries"] = [c["name"] for c in candidates]
        return res

    last_global = float(work_state.get("last_global_refresh_at") or 0.0)
    if last_global > 0.0 and (now_ts - last_global) < global_cooldown_sec:
        _sync_back()
        res["status"] = "deferred_cooldown"
        res["planned_libraries"] = [c["name"] for c in candidates]
        return res

    # Global coalescing: ONE POST /Library/Refresh for ALL eligible empty libraries in this cycle.
    batch_id = f"fis-{int(now_ts)}"
    ok = bool(jellyfin.refresh_library(throttle_sec=0.0))
    if ok:
        work_state["last_global_refresh_at"] = now_ts
        work_state["last_global_batch_id"] = batch_id
        for cand in candidates:
            ent = cand["entry"]
            ent["status"] = "pending_verify"
            ent["attempts"] = int(ent.get("attempts") or 0) + 1
            ent["triggered_at"] = now_ts
            ent["scan_started_seen"] = False
            ent["last_batch_id"] = batch_id
            ent["last_error"] = ""
        state_changed = True
        res["status"] = "triggered"
        res["refreshed"] = True
        res["refreshed_libraries"] = [c["name"] for c in candidates]
    else:
        for cand in candidates:
            ent = cand["entry"]
            attempts = int(ent.get("attempts") or 0) + 1
            ent["attempts"] = attempts
            if attempts >= max_attempts:
                ent["status"] = "exhausted"
                ent["last_error"] = "POST /Library/Refresh failed"
            else:
                idx = min(max(attempts - 1, 0), len(backoff_schedule_sec) - 1)
                wait_s = float(backoff_schedule_sec[idx])
                ent["status"] = "backoff"
                ent["next_retry_at"] = now_ts + wait_s
                ent["last_error"] = "POST /Library/Refresh failed"
        state_changed = True
        res["status"] = "refresh_failed"
        res["warnings"].append("first_import_scan: POST /Library/Refresh failed; entered bounded backoff")

    _sync_back()
    return res
