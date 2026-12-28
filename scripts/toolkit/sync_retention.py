"""Fail-closed 3-stage storage retention planner (proposal-only by default).

Design invariants:
  - Normal operation (stage 0) produces zero deletion proposals.
  - Protects tagged items (keep/favorite/protected/...), favorites (even in stage 3
    unless stage3_delete_favorites=True), active playback sessions, exclusions,
    and items within minimum retention/inactivity windows.
  - Fails closed (blocked=True, zero proposals) if mount integrity fails OR any
    required API snapshot is missing/malformed.
  - Never deletes files directly unless an explicit caller passes apply=True,
    delete_enabled=True, and passes StorageGuard.jit_write_probe().
"""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
from typing import Any, Callable, Optional

from .media_check import FAR_FUTURE, parse_iso_date
from .storage import StorageGuard
from .sync_config import SyncSettings
from .sync_media_ops import has_protected_tag, identity_keys

UTC = datetime.timezone.utc


@dataclass(frozen=True)
class RetentionCandidate:
    media_type: str
    item_id: str
    title: str
    size_bytes: int
    last_activity: str
    reason: str
    delete_endpoint: str = ""


@dataclass
class RetentionPlan:
    stage: int
    used_pct: float
    target_pct: float
    blocked: bool = False
    block_reasons: list[str] = field(default_factory=list)
    protected_count: int = 0
    bytes_needed: int = 0
    bytes_selected: int = 0
    candidates: list[RetentionCandidate] = field(default_factory=list)
    pause_downloader: bool = False
    applied_deletions: list[str] = field(default_factory=list)
    dry_run: bool = True


def compute_storage_stage(used_pct: float, current_stage: int, settings: SyncSettings) -> tuple[int, float]:
    """Compute hysteresis-aware storage stage (0..3) and its recovery target."""
    if used_pct >= settings.storage_stage3_trigger_pct:
        return 3, settings.storage_stage3_target_pct
    if used_pct >= settings.storage_stage2_trigger_pct:
        if current_stage >= 3 and used_pct > settings.storage_stage3_target_pct:
            return 3, settings.storage_stage3_target_pct
        return 2, settings.storage_stage2_target_pct
    if used_pct >= settings.storage_stage1_trigger_pct:
        if current_stage >= 2 and used_pct > settings.storage_stage2_target_pct:
            return 2, settings.storage_stage2_target_pct
        return 1, settings.storage_stage1_target_pct

    # Recovery hysteresis while a stage is active
    if current_stage == 3 and used_pct > settings.storage_stage3_target_pct:
        return 3, settings.storage_stage3_target_pct
    if current_stage == 2 and used_pct > settings.storage_stage2_target_pct:
        return 2, settings.storage_stage2_target_pct
    if current_stage == 1 and used_pct > settings.storage_stage1_target_pct:
        return 1, settings.storage_stage1_target_pct
    return 0, settings.storage_stage1_target_pct


def is_item_protected(
    item: dict[str, Any],
    *,
    stage: int,
    now: datetime.datetime,
    settings: SyncSettings,
    protected_keys: set[str],
    active_keys: set[str],
) -> tuple[bool, str]:
    """Evaluate whether an item must be retained under the current stage policy."""
    keys = identity_keys(item)
    if keys & active_keys:
        return True, "active_playback"
    if keys & protected_keys:
        return True, "excluded_or_favorite_key"

    tag_labels = item.get("tag_labels") or item.get("tags_labels") or []
    if has_protected_tag(tag_labels, settings.protected_tags):
        return True, "protected_tag"

    is_fav = bool(item.get("is_favorite", False))
    if is_fav and (stage < 3 or not settings.stage3_delete_favorites):
        return True, "favorite_protected"

    raw_added = str(item.get("added_at") or item.get("added") or "").strip()
    added_dt = parse_iso_date(raw_added) if raw_added else FAR_FUTURE
    if added_dt == FAR_FUTURE:
        return True, "missing_import_date"

    watched_raw = item.get("last_watched_at")
    watched_dt = parse_iso_date(str(watched_raw)) if watched_raw else None
    is_watched = bool(item.get("watched", False))
    in_progress = bool(item.get("in_progress", False))

    if stage == 1:
        if (now - added_dt).total_seconds() < settings.retention_min_days * 86400:
            return True, "min_retention_age"
        if in_progress:
            return True, "in_progress"
        if is_watched and (watched_dt is None or watched_dt == FAR_FUTURE):
            return True, "missing_watch_date"
        if watched_dt is not None and watched_dt != FAR_FUTURE:
            if (now - watched_dt).total_seconds() < settings.inactive_watch_days * 86400:
                return True, "recent_watch_activity"
        return False, "stage1_inactive_eligible"

    if stage == 2:
        if in_progress:
            return True, "in_progress"
        if (now - added_dt).total_seconds() < settings.storage_stage2_min_age_hours * 3600:
            return True, "stage2_min_age_hours"
        return False, "stage2_eligible"

    # Stage 3 (non-favorites, or favorites only if explicitly opted in above)
    return False, "stage3_critical_eligible"


def plan_retention_actions(
    *,
    items: Optional[list[dict[str, Any]]],
    active_sessions: Optional[list[dict[str, Any]]],
    exclusions: Optional[list[dict[str, Any]]],
    total_bytes: Optional[int],
    used_bytes: Optional[int],
    current_stage: int,
    settings: SyncSettings,
    guard: StorageGuard,
    now: Optional[datetime.datetime] = None,
    delete_fn: Optional[Callable[[RetentionCandidate], bool]] = None,
    apply: bool = False,
) -> RetentionPlan:
    """Build (and only with explicit triple opt-in execute) a fail-closed retention plan."""
    cur_now = now or datetime.datetime.now(UTC)

    # 1. Fail-closed mount guard check
    m_ok, m_errs = guard.verify_integrity()
    if not m_ok:
        return RetentionPlan(
            stage=current_stage,
            used_pct=0.0,
            target_pct=settings.storage_stage1_target_pct,
            blocked=True,
            block_reasons=[f"mount_guard: {e}" for e in m_errs],
            dry_run=True,
        )

    # 2. Fail-closed disk & API data checks
    block_reasons: list[str] = []
    if total_bytes is None or used_bytes is None or total_bytes <= 0 or used_bytes < 0:
        block_reasons.append("disk usage unreadable or invalid")
    if items is None or not isinstance(items, list):
        block_reasons.append("media library API data missing or invalid")
    if active_sessions is None or not isinstance(active_sessions, list):
        block_reasons.append("active playback sessions API data missing or invalid")
    if exclusions is None or not isinstance(exclusions, list):
        block_reasons.append("exclusions API data missing or invalid")
    if block_reasons:
        return RetentionPlan(
            stage=current_stage,
            used_pct=0.0,
            target_pct=settings.storage_stage1_target_pct,
            blocked=True,
            block_reasons=block_reasons,
            dry_run=True,
        )

    assert total_bytes is not None and used_bytes is not None
    assert items is not None and active_sessions is not None and exclusions is not None

    used_pct = min(100.0, (used_bytes / float(total_bytes)) * 100.0)
    stage, target_pct = compute_storage_stage(used_pct, current_stage, settings)
    if stage == 0:
        return RetentionPlan(
            stage=0,
            used_pct=round(used_pct, 2),
            target_pct=target_pct,
            dry_run=True,
        )

    active_keys: set[str] = set()
    for sess in active_sessions:
        if isinstance(sess, dict) and isinstance(sess.get("NowPlayingItem"), dict):
            active_keys.update(identity_keys(sess["NowPlayingItem"]))

    protected_keys: set[str] = set()
    for excl in exclusions:
        if isinstance(excl, dict):
            protected_keys.update(identity_keys(excl))

    eligible: list[tuple[int, datetime.datetime, RetentionCandidate]] = []
    protected_count = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        is_prot, reason = is_item_protected(
            item,
            stage=stage,
            now=cur_now,
            settings=settings,
            protected_keys=protected_keys,
            active_keys=active_keys,
        )
        if is_prot:
            protected_count += 1
            continue
        size_b = max(0, int(item.get("size_bytes") or 0))
        if size_b <= 0:
            continue
        watched_flag = 0 if item.get("watched") else 1
        last_dt = parse_iso_date(str(item.get("last_watched_at") or item.get("added_at") or ""))
        cand = RetentionCandidate(
            media_type=str(item.get("media_type") or "movie"),
            item_id=str(item.get("id") or ""),
            title=str(item.get("title") or "Untitled"),
            size_bytes=size_b,
            last_activity="" if last_dt == FAR_FUTURE else last_dt.isoformat(),
            reason=reason,
            delete_endpoint=str(item.get("delete_endpoint") or ""),
        )
        eligible.append((watched_flag, last_dt, cand))

    # Prefer watched/oldest items first
    eligible.sort(key=lambda tup: (tup[0], tup[1], tup[2].title.lower()))

    target_bytes = int((target_pct / 100.0) * total_bytes)
    bytes_needed = max(0, used_bytes - target_bytes)
    selected: list[RetentionCandidate] = []
    selected_bytes = 0
    for _wf, _dt, cand in eligible:
        selected.append(cand)
        selected_bytes += cand.size_bytes
        if selected_bytes >= bytes_needed:
            break

    pause_dl = bytes_needed > 0 and selected_bytes < bytes_needed
    can_delete = (
        apply
        and not settings.dry_run
        and settings.retention_delete_enabled
        and delete_fn is not None
    )
    plan = RetentionPlan(
        stage=stage,
        used_pct=round(used_pct, 2),
        target_pct=target_pct,
        protected_count=protected_count,
        bytes_needed=bytes_needed,
        bytes_selected=selected_bytes,
        candidates=selected,
        pause_downloader=pause_dl,
        dry_run=not can_delete,
    )

    if not can_delete or not selected:
        return plan

    # JIT write+fsync probe right before any opted-in deletion
    jit_ok, jit_errs = guard.jit_write_probe()
    if not jit_ok:
        plan.blocked = True
        plan.block_reasons = [f"jit_guard: {e}" for e in jit_errs]
        plan.dry_run = True
        return plan

    for cand in selected:
        # Re-verify mount integrity and JIT write probe right before every single deletion
        m_ok_jit, m_errs_jit = guard.verify_integrity()
        if not m_ok_jit:
            plan.blocked = True
            plan.block_reasons.extend(f"predelete_mount_guard: {e}" for e in m_errs_jit)
            break
        j_ok_jit, j_errs_jit = guard.jit_write_probe()
        if not j_ok_jit:
            plan.blocked = True
            plan.block_reasons.extend(f"predelete_jit_guard: {e}" for e in j_errs_jit)
            break
        if delete_fn(cand):
            plan.applied_deletions.append(f"{cand.media_type}:{cand.item_id}:{cand.title}")
    return plan


def plan_season_retention_actions(
    *,
    episodes: Optional[list[dict[str, Any]]],
    series_tags_by_id: Optional[dict[str, list[str]]],
    active_sessions: Optional[list[dict[str, Any]]],
    favorite_episode_ids: Optional[set[str]],
    settings: SyncSettings,
    stage: int,
    keep_latest_season: bool = True,
    now: Optional[datetime.datetime] = None,
) -> dict[str, Any]:
    """Proposal-only planner identifying oldest eligible whole seasons inside a series.

    Never deletes files itself. Protects any season containing a favorited episode,
    active playback session, protected series tag, recent activity, or the latest season.
    """
    if stage <= 0:
        return {"ok": True, "dry_run": True, "blocked": False, "proposals": [], "protected_seasons": 0}
    if not isinstance(episodes, list) or not isinstance(active_sessions, list) or favorite_episode_ids is None:
        return {"ok": False, "dry_run": True, "blocked": True, "reason": "season_retention_data_missing", "proposals": []}

    cur_now = now or datetime.datetime.now(UTC)
    tags_map = series_tags_by_id or {}
    active_keys: set[str] = set()
    for sess in active_sessions:
        if isinstance(sess, dict) and isinstance(sess.get("NowPlayingItem"), dict):
            active_keys.update(identity_keys(sess["NowPlayingItem"]))

    grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
    max_season_by_series: dict[str, int] = {}
    for ep in episodes:
        if not isinstance(ep, dict):
            continue
        sid = str(ep.get("seriesId") or ep.get("series_id") or "").strip()
        snum = ep.get("seasonNumber") if "seasonNumber" in ep else ep.get("season_number")
        if not sid or snum is None:
            continue
        try:
            s_int = int(snum)
        except (TypeError, ValueError):
            continue
        if s_int < 1:
            continue
        grouped.setdefault((sid, s_int), []).append(ep)
        max_season_by_series[sid] = max(max_season_by_series.get(sid, 0), s_int)

    proposals: list[dict[str, Any]] = []
    protected_seasons = 0
    for (sid, s_int), eps in sorted(grouped.items()):
        if has_protected_tag(tags_map.get(sid) or [], settings.protected_tags):
            protected_seasons += 1
            continue
        if keep_latest_season and s_int >= max_season_by_series.get(sid, s_int):
            protected_seasons += 1
            continue
        blocked_reason = ""
        total_size = 0
        latest_activity: Optional[datetime.datetime] = None
        all_watched = True
        for ep in eps:
            eid = str(ep.get("id") or "")
            if eid in favorite_episode_ids or bool(ep.get("is_favorite", False)):
                blocked_reason = "favorite_episode"
                break
            if identity_keys(ep) & active_keys:
                blocked_reason = "active_playback"
                break
            if not bool(ep.get("watched", False)):
                all_watched = False
            if stage < 3 and bool(ep.get("in_progress", False)):
                blocked_reason = "in_progress"
                break
            raw_dt = str(ep.get("last_watched_at") or ep.get("added_at") or "").strip()
            ep_dt = parse_iso_date(raw_dt) if raw_dt else FAR_FUTURE
            if ep_dt == FAR_FUTURE:
                blocked_reason = "missing_import_date"
                break
            if latest_activity is None or ep_dt > latest_activity:
                latest_activity = ep_dt
            total_size += max(0, int(ep.get("size_bytes") or 0))
        if blocked_reason or total_size <= 0 or latest_activity is None:
            protected_seasons += 1
            continue
        if stage == 1:
            if (cur_now - latest_activity).total_seconds() < settings.retention_min_days * 86400:
                protected_seasons += 1
                continue
        elif stage == 2:
            if (cur_now - latest_activity).total_seconds() < settings.storage_stage2_min_age_hours * 3600:
                protected_seasons += 1
                continue
        proposals.append(
            {
                "series_id": sid,
                "season_number": s_int,
                "episode_count": len(eps),
                "size_bytes": total_size,
                "all_watched": all_watched,
                "last_activity": latest_activity.isoformat() if latest_activity else "",
                "reason": f"stage{stage}_season_eligible",
            }
        )

    proposals.sort(key=lambda p: (0 if p["all_watched"] else 1, p["last_activity"], p["season_number"]))
    return {
        "ok": True,
        "dry_run": True,
        "blocked": False,
        "protected_seasons": protected_seasons,
        "proposals": proposals,
    }
