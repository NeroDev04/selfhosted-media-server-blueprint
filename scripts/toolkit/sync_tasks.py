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

from pathlib import Path
import shutil
from typing import Any, Optional

from .http_client import sanitize_text
from .media_titles import normalize_title
from .sync_config import SyncSettings
from .sync_media_ops import RetryCircuitBreaker, classify_queue_record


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
) -> dict[str, Any]:
    """Ensure protected/favorite Radarr/Sonarr items appear in Maintainerr exclusions."""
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
            if not (labels & protected_tags):
                continue
            tmdb_id = item.get("tmdbId")
            if not tmdb_id or str(tmdb_id) in excluded_tmdb:
                continue
            title = _safe_str(item.get("title") or f"tmdb-{tmdb_id}")
            payload = {"tmdbId": int(tmdb_id), "type": mtype, "collectionId": None}
            result["proposals"].append({"service": app_name, "title": title, "tmdb_id": int(tmdb_id)})
            if apply_actions and maintainerr.add_exclusion(payload):
                excluded_tmdb.add(str(tmdb_id))
                result["applied"].append({"service": app_name, "title": title, "tmdb_id": int(tmdb_id)})
    return result


def run_deletion_sync_task(
    *,
    radarr: Any,
    sonarr: Any,
    protected_tags: frozenset[str],
    mount_ok: bool,
    retention_delete_enabled: bool,
    apply_actions: bool,
) -> dict[str, Any]:
    """Identify missing-file library entries; never deletes unless retention opt-in + mount_ok."""
    can_delete = bool(apply_actions and mount_ok and retention_delete_enabled)
    result: dict[str, Any] = {"enabled": True, "dry_run": not can_delete, "proposals": [], "applied": [], "blocked": False}
    if not mount_ok:
        result["blocked"] = True
        result["reason"] = "mount_guard failed"
        return result
    if apply_actions and not retention_delete_enabled:
        result["blocked"] = True
        result["reason"] = "MEDIA_SYNC_RETENTION_DELETE_ENABLED is false"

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
                continue
            path = str(item.get("path") or "").strip()
            has_file = bool(item.get("hasFile", False)) if app_name == "radarr" else int((item.get("statistics") or {}).get("episodeFileCount", 0) or 0) > 0
            if not has_file or not path or Path(path).exists():
                continue
            title = _safe_str(item.get("title") or f"item-{item['id']}")
            del_ep = f"{endpoint}/{item['id']}?deleteFiles=false&addImportListExclusion=false"
            result["proposals"].append({"service": app_name, "id": item["id"], "title": title, "reason": "missing_on_disk"})
            if can_delete and client.delete_item(del_ep):
                result["applied"].append({"service": app_name, "id": item["id"], "title": title})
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
) -> dict[str, Any]:
    """Find stale orphaned completed staging folders; deletes only when fail-closed gates pass."""
    result: dict[str, Any] = {"enabled": True, "dry_run": not apply_actions, "proposals": [], "applied": [], "blocked": False}
    if not mount_ok:
        result["blocked"] = True
        result["reason"] = "mount_guard failed"
        return result
    if not downloads_dir:
        result["blocked"] = True
        result["reason"] = "MEDIA_SYNC_DOWNLOADS_DIR not set"
        return result
    if active_titles is None:
        result["blocked"] = True
        result["reason"] = "active queue unavailable (fail-closed)"
        return result

    base = Path(downloads_dir)
    if not base.is_dir() or base.is_symlink():
        result["blocked"] = True
        result["reason"] = "downloads_dir missing or symlink"
        return result

    base_resolved = base.resolve()
    min_age_sec = max_age_hours * 3600.0
    norm_active = {normalize_title(t) for t in active_titles if t}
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
        result["proposals"].append({"path": entry.name, "age_hours": round(age / 3600.0, 1)})
        if apply_actions:
            try:
                shutil.rmtree(resolved)
                result["applied"].append({"path": entry.name})
            except OSError:
                continue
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
