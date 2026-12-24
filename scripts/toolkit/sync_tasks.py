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

import hashlib
import json
from pathlib import Path
import shutil
import time
from typing import Any, Optional

from .http_client import sanitize_text
from .media_check import FAR_FUTURE, parse_iso_date
from .media_titles import extract_canonical_title, normalize_title, season_episode_from_text
from .sync_config import SyncSettings
from .sync_media_ops import RetryCircuitBreaker, classify_queue_record, identity_keys
from .sync_queue import compute_tuning_diff

MAX_RECOVERY_RECORDS = 100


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
            title = _safe_str(rec.get("title") or output_path)
            result["proposals"].append({"service": app_name, "action": cmd_name, "title": title, "path": output_path})
            if apply_actions and client.post_command({"name": cmd_name, "path": output_path}):
                result["applied"].append({"service": app_name, "action": cmd_name, "title": title})
    return result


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
) -> dict[str, Any]:
    """Propose or apply blocklist+remove on fatal/stuck queue items within retry budget."""
    result: dict[str, Any] = {"enabled": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "blocked": False}
    if queue_records is None:
        result["blocked"] = True
        result["reason"] = f"{app_name} queue unavailable"
        return result

    for rec in queue_records:
        if not isinstance(rec, dict):
            continue
        cls = classify_queue_record(
            rec,
            first_seen=first_seen,
            now=now,
            fatal_grace_sec=settings.fatal_grace_sec,
            stuck_deadman_sec=settings.stuck_deadman_sec,
        )
        if cls not in ("fatal_reject", "stuck_deadman"):
            continue
        qid = rec.get("id")
        if qid is None:
            continue
        title = _safe_str(rec.get("title") or f"queue-{qid}")
        key = f"heal:{app_name}:{qid}:{title}"
        allowed, _ = breaker.should_attempt(key, now=now)
        if not allowed:
            continue
        result["proposals"].append({"service": app_name, "queue_id": qid, "classification": cls, "title": title})
        if apply_actions:
            ok = client.remove_queue_item(qid, blocklist=True, skip_redownload=False)
            breaker.record_failure(key, now=now)
            if ok:
                result["applied"].append({"service": app_name, "queue_id": qid, "title": title})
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
) -> dict[str, Any]:
    """Propose or trigger cooldown-gated searches for monitored missing items."""
    result: dict[str, Any] = {"enabled": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "blocked": False}
    if items is None:
        result["blocked"] = True
        result["reason"] = f"{app_name} library unavailable"
        return result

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
            is_missing = not bool(item.get("hasFile", False))
        else:
            stats = item.get("statistics") or {}
            is_missing = int(stats.get("episodeFileCount", 0) or 0) < int(stats.get("episodeCount", 0) or 0)
        if not is_missing:
            continue
        title = _safe_str(item.get("title") or f"item-{item_id}")
        key = f"backlog:{app_name}:{item_id}"
        allowed, _ = breaker.should_attempt(key, now=now)
        if not allowed:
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
) -> dict[str, Any]:
    """Propagate Jellyfin user favorites as protection tags in Radarr/Sonarr."""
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
        favs = jellyfin.user_favorites(uid) or []
        for fav in favs:
            if not isinstance(fav, dict):
                continue
            fav_keys.update(_item_provider_keys(fav))
            if fav.get("Name"):
                fav_titles.add(normalize_title(str(fav["Name"])))

    if not fav_keys and not fav_titles:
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
            if not matched:
                continue
            existing_tags = list(item.get("tags") or [])
            if fav_tag_id is not None and fav_tag_id in existing_tags:
                continue
            title = _safe_str(item.get("title") or f"item-{item['id']}")
            result["proposals"].append({"service": app_name, "id": item["id"], "title": title, "tag": favorite_tag})
            if apply_actions:
                tid = fav_tag_id if fav_tag_id is not None else client.ensure_tag(favorite_tag)
                if tid is None:
                    continue
                fav_tag_id = tid
                updated = {**item, "tags": sorted(set(existing_tags) | {tid})}
                if client.update_item(f"{endpoint}/{item['id']}", updated):
                    result["applied"].append({"service": app_name, "id": item["id"], "title": title, "tag": favorite_tag})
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


def _canonical_plan_hash(proposals: list[dict[str, Any]]) -> str:
    canonical = json.dumps(proposals, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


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
    active_terms: Optional[set[str]] = None,
    max_deletions: int = 3,
    confirm_hash: str = "",
    require_confirm_hash: bool = False,
    recovery_log: Optional[list[dict[str, Any]]] = None,
    now: float = 0.0,
) -> dict[str, Any]:
    """Identify missing-file library entries with optional Seerr request reconciliation.

    Never deletes unless mount_ok, retention_delete_enabled, apply_actions, bounded cap,
    and (when required) plan SHA-256 confirmation all succeed. Saves recovery records
    before any deletion call so operators can restore entries if needed.
    """
    can_delete = bool(apply_actions and mount_ok and retention_delete_enabled)
    result: dict[str, Any] = {
        "enabled": True,
        "dry_run": not can_delete,
        "plan_sha256": "",
        "proposals": [],
        "applied": [],
        "request_proposals": [],
        "request_applied": [],
        "skipped_protected": 0,
        "blocked": False,
    }
    if not mount_ok:
        result["blocked"] = True
        result["reason"] = "mount_guard failed"
        return result
    if apply_actions and not retention_delete_enabled:
        result["blocked"] = True
        result["reason"] = "MEDIA_SYNC_RETENTION_DELETE_ENABLED is false"

    active_keys: set[str] = set()
    if isinstance(jellyfin_sessions, list):
        for sess in jellyfin_sessions:
            if isinstance(sess, dict) and isinstance(sess.get("NowPlayingItem"), dict):
                active_keys.update(identity_keys(sess["NowPlayingItem"]))
    norm_terms = {normalize_title(t) for t in (active_terms or set()) if t}

    pending_targets: list[tuple[str, Any, dict[str, Any], str, str]] = []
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
        for item in items:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            labels = {tag_map.get(int(t), "").strip().lower() for t in (item.get("tags") or []) if str(t).isdigit()}
            if labels & protected_tags:
                result["skipped_protected"] += 1
                continue
            if active_keys and (identity_keys(item) & active_keys):
                result["skipped_protected"] += 1
                continue
            title_raw = str(item.get("title") or f"item-{item['id']}")
            if norm_terms and normalize_title(title_raw) in norm_terms:
                result["skipped_protected"] += 1
                continue
            path = str(item.get("path") or "").strip()
            has_file = bool(item.get("hasFile", False)) if app_name == "radarr" else int((item.get("statistics") or {}).get("episodeFileCount", 0) or 0) > 0
            if not has_file or not path or Path(path).exists():
                continue
            title = _safe_str(title_raw)
            del_ep = f"{endpoint}/{item['id']}?deleteFiles=false&addImportListExclusion=false"
            prop = {"service": app_name, "id": item["id"], "title": title, "reason": "missing_on_disk"}
            result["proposals"].append(prop)
            pending_targets.append((app_name, client, item, title, del_ep))

    # Optional Seerr request reconciliation (strictly scoped to missing target tmdbId/tvdbId)
    matched_requests: list[tuple[int | str, str]] = []
    if sync_seerr_requests and seerr is not None and getattr(seerr, "configured", False):
        if not isinstance(seerr_requests, list):
            result["blocked"] = True
            result["reason"] = "seerr requests unavailable (fail-closed)"
        else:
            target_tmdb = {str(it.get("tmdbId")) for _a, _c, it, _t, _e in pending_targets if it.get("tmdbId")}
            target_tvdb = {str(it.get("tvdbId")) for _a, _c, it, _t, _e in pending_targets if it.get("tvdbId")}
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

    result["plan_sha256"] = _canonical_plan_hash(result["proposals"]) if result["proposals"] else ""

    if len(pending_targets) > max(1, int(max_deletions)):
        result["blocked"] = True
        result["reason"] = f"max_deletions_exceeded:{len(pending_targets)}>{max_deletions}"
        result["dry_run"] = True
        return result

    if can_delete and pending_targets and (require_confirm_hash or confirm_hash):
        clean_hash = (confirm_hash or "").strip().lower()
        if not result["plan_sha256"] or clean_hash != result["plan_sha256"].lower():
            result["blocked"] = True
            result["reason"] = "confirm_hash_mismatch"
            result["dry_run"] = True
            return result

    if not can_delete or result["blocked"]:
        return result

    ts = now if now > 0 else time.time()
    deleted_any = False
    for app_name, client, item, title, del_ep in pending_targets:
        if recovery_log is not None:
            recovery_log.append(
                {
                    "timestamp": ts,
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
            )
            if len(recovery_log) > MAX_RECOVERY_RECORDS:
                del recovery_log[:-MAX_RECOVERY_RECORDS]
        if client.delete_item(del_ep):
            deleted_any = True
            result["applied"].append({"service": app_name, "id": item["id"], "title": title})

    if deleted_any and matched_requests and seerr is not None and hasattr(seerr, "delete_request"):
        for rid, _reason in matched_requests:
            if seerr.delete_request(rid):
                result["request_applied"].append({"service": "seerr", "request_id": rid})
    return result


def run_request_healing_task(
    *,
    seerr: Any,
    requests: Optional[list[dict[str, Any]]],
    breaker: RetryCircuitBreaker,
    now: float,
    apply_actions: bool,
) -> dict[str, Any]:
    """Propose or apply retries on failed Seerr requests within retry budget."""
    result: dict[str, Any] = {"enabled": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "blocked": False}
    if requests is None:
        result["blocked"] = True
        result["reason"] = "seerr requests unavailable"
        return result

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
        allowed, _ = breaker.should_attempt(key, now=now)
        if not allowed:
            continue
        result["proposals"].append({"service": "seerr", "request_id": rid, "action": "retry"})
        if apply_actions:
            ok = seerr.retry_request(rid)
            breaker.record_failure(key, now=now)
            if ok:
                result["applied"].append({"service": "seerr", "request_id": rid, "action": "retry"})
    return result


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
) -> dict[str, Any]:
    """Find stale orphaned completed (and optional incomplete) staging folders; fail-closed."""
    result: dict[str, Any] = {"enabled": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "blocked": False}
    if not mount_ok:
        result["blocked"] = True
        result["reason"] = "mount_guard failed"
        return result
    if not downloads_dir and not incomplete_dir:
        result["blocked"] = True
        result["reason"] = "MEDIA_SYNC_DOWNLOADS_DIR not set"
        return result
    if active_titles is None:
        result["blocked"] = True
        result["reason"] = "active queue unavailable (fail-closed)"
        return result

    norm_active = {normalize_title(t) for t in active_titles if t}
    targets: list[tuple[str, str, float]] = []
    if downloads_dir:
        targets.append(("complete", downloads_dir, max_age_hours))
    if incomplete_dir:
        targets.append(("incomplete", incomplete_dir, incomplete_max_age_hours))

    any_valid = False
    for kind, raw_dir, age_hours in targets:
        base = Path(raw_dir)
        if not base.is_dir() or base.is_symlink():
            if kind == "complete":
                result["blocked"] = True
                result["reason"] = "downloads_dir missing or symlink"
                return result
            continue
        any_valid = True
        base_resolved = base.resolve()
        min_age_sec = max(1.0, float(age_hours)) * 3600.0
        for entry in sorted(base.iterdir()):
            if entry.is_symlink() or not entry.is_dir():
                continue
            try:
                resolved = entry.resolve()
                if base_resolved not in resolved.parents:
                    continue
                age = now - entry.stat().st_mtime
            except OSError:
                continue
            if age < min_age_sec:
                continue
            if normalize_title(entry.name) in norm_active:
                continue
            result["proposals"].append({"kind": kind, "path": entry.name, "age_hours": round(age / 3600.0, 1)})
            if apply_actions:
                try:
                    shutil.rmtree(resolved)
                    result["applied"].append({"kind": kind, "path": entry.name})
                except OSError:
                    continue
    if not any_valid:
        result["blocked"] = True
        result["reason"] = "downloads_dir missing or symlink"
    return result


def run_unfound_movies_task(
    *,
    movies: Optional[list[dict[str, Any]]],
    alerted_ids: set[str],
    grace_sec: float,
    now: float,
) -> dict[str, Any]:
    """Read-only monitor emitting one-time alerts for monitored missing movies past grace period."""
    import datetime

    result: dict[str, Any] = {"enabled": True, "dry_run": True, "proposals": [], "applied": [], "alerts": [], "blocked": False}
    if movies is None:
        result["blocked"] = True
        result["reason"] = "radarr library unavailable"
        return result

    cur_now = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
    live_missing: set[str] = set()
    for movie in movies:
        if not isinstance(movie, dict) or movie.get("id") is None:
            continue
        mid = str(movie["id"])
        if not movie.get("monitored", False) or bool(movie.get("hasFile", False)):
            alerted_ids.discard(mid)
            continue
        live_missing.add(mid)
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
        alert = {"service": "radarr", "id": movie["id"], "title": title, "age_hours": round(age_sec / 3600.0, 1)}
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
    enable_purge: bool = False,
    libraries_ok: bool = False,
    apply_actions: bool,
) -> dict[str, Any]:
    """Optional sequential episode prioritization and deleted-title slot purge for SABnzbd."""
    result: dict[str, Any] = {"enabled": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "blocked": False}
    if not getattr(sab, "configured", False) or sab_queue is None:
        result["blocked"] = True
        result["reason"] = "sabnzbd queue unavailable"
        return result

    if enable_purge and purge_titles and not libraries_ok:
        result["blocked"] = True
        result["reason"] = "libraries unavailable for safe purge (fail-closed)"
        return result

    slots = [s for s in (sab_queue.get("slots") or []) if isinstance(s, dict) and s.get("nzo_id")]

    # 1. Sequential TV episode prioritization within same series+season
    grouped: dict[tuple[str, int], list[tuple[int, int, str, str]]] = {}
    for idx, slot in enumerate(slots):
        fname = str(slot.get("filename") or "")
        se = season_episode_from_text(fname)
        if se is None:
            continue
        # Strip season/episode & format tokens for series grouping key
        norm_base = normalize_title(extract_canonical_title(fname))
        if not norm_base:
            continue
        grouped.setdefault((norm_base, se[0]), []).append((se[1], idx, str(slot["nzo_id"]), _safe_str(fname)))

    for (_base, _season), entries in grouped.items():
        if len(entries) < 2:
            continue
        by_ep = sorted(entries, key=lambda x: x[0])
        by_queue = sorted(entries, key=lambda x: x[1])
        if [e[2] for e in by_ep] == [e[2] for e in by_queue]:
            continue
        # Promote earliest episode to High (1), leave middle Normal (0), later Low (-1)
        for pos, (ep_num, _idx, nzo_id, title) in enumerate(by_ep):
            target_prio = 1 if pos == 0 else (0 if pos == 1 else -1)
            result["proposals"].append({"action": "priority", "nzo_id": nzo_id, "episode": ep_num, "priority": target_prio, "title": title})
            if apply_actions and sab.queue_priority(nzo_id, target_prio):
                result["applied"].append({"action": "priority", "nzo_id": nzo_id, "priority": target_prio})

    # 2. Optional purge of slots matching explicitly deleted titles (requires readable libraries!)
    if enable_purge and purge_titles:
        if not libraries_ok:
            result["blocked"] = True
            result["reason"] = "libraries unavailable for safe purge (fail-closed)"
            return result
        norm_purge = {normalize_title(t) for t in purge_titles if t}
        for slot in slots:
            fname = str(slot.get("filename") or "")
            if normalize_title(fname) in norm_purge:
                nzo_id = str(slot["nzo_id"])
                result["proposals"].append({"action": "purge", "nzo_id": nzo_id, "title": _safe_str(fname)})
                if apply_actions and sab.delete_queue_item(nzo_id, del_files=False):
                    result["applied"].append({"action": "purge", "nzo_id": nzo_id})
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
) -> dict[str, Any]:
    """Optional ManualImport fallback for blocked completed downloads (strict containment & uniqueness)."""
    result: dict[str, Any] = {"enabled": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "blocked": False}
    if not mount_ok:
        result["blocked"] = True
        result["reason"] = "mount_guard failed"
        return result
    if not downloads_dir:
        result["blocked"] = True
        result["reason"] = "MEDIA_SYNC_DOWNLOADS_DIR not set"
        return result
    if queue_records is None:
        result["blocked"] = True
        result["reason"] = f"{app_name} queue unavailable"
        return result
    base = Path(downloads_dir)
    if not base.is_dir() or base.is_symlink():
        result["blocked"] = True
        result["reason"] = "downloads_dir missing or symlink"
        return result
    base_resolved = base.resolve()
    min_bytes = int(max(1.0, float(min_size_mb)) * 1024 * 1024)

    for rec in queue_records:
        if not isinstance(rec, dict):
            continue
        state = str(rec.get("trackedDownloadState") or "").lower()
        if state not in ("importblocked", "importpending"):
            continue
        out_raw = str(rec.get("outputPath") or "").strip()
        if not out_raw:
            continue
        out_path = Path(out_raw)
        if out_path.is_symlink():
            continue
        try:
            out_resolved = out_path.resolve()
            if out_resolved != base_resolved and base_resolved not in out_resolved.parents:
                continue
        except OSError:
            continue
        cands = client.manual_import_candidates(out_raw)
        if not isinstance(cands, list):
            continue
        valid_files: list[dict[str, Any]] = []
        for cand in cands:
            if not isinstance(cand, dict) or not cand.get("path"):
                continue
            fname = Path(str(cand["path"])).name.lower()
            if "sample" in fname:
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
        title = _safe_str(rec.get("title") or picked.get("path"))
        payload_file: dict[str, Any] = {
            "path": picked["path"],
            "folderName": str(picked.get("folderName") or out_path.name),
            "quality": picked.get("quality") or {},
            "languages": picked.get("languages") or [],
            "importMode": "auto",
        }
        if app_name == "radarr":
            payload_file["movieId"] = int((picked.get("movie") or {}).get("id") or 0)
            if not payload_file["movieId"]:
                continue
        else:
            payload_file["seriesId"] = int((picked.get("series") or {}).get("id") or 0)
            ep_ids = [int(e["id"]) for e in (picked.get("episodes") or []) if isinstance(e, dict) and e.get("id")]
            if not payload_file["seriesId"] or not ep_ids:
                continue
            payload_file["episodeIds"] = ep_ids
        cmd = {"name": "ManualImport", "files": [payload_file]}
        result["proposals"].append({"service": app_name, "title": title, "path": sanitize_text(str(picked["path"]))})
        if apply_actions and client.post_command(cmd):
            result["applied"].append({"service": app_name, "title": title})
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
