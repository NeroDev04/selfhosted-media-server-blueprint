"""Opt-in automatic 3-stage storage retention & emergency cleanup (default OFF).

Matches the operational semantics of a 3-stage hysteresis storage guardian WITHOUT
inventing an extra quarantine wait:
  - Normal (< stage1_trigger_pct, default 80%): zero deletions.
  - Stage 1 (80% -> 75%): unwatched/inactive items >= `retention_min_days` (default 60d)
    since INITIAL import (upgrades never reset the clock; NO fallback if import date is
    missing). Protects favorites (movie/series/season/episode across ALL non-service
    users), protected tags, active playback streams, active downloads/imports, and
    binge progress (unwatched later season when an earlier season is active/recent).
  - Stage 2 (90% -> 85%): lifts the 60-day cap while keeping `storage_stage2_min_age_hours`
    (default 24h) newly-imported protection; prefers finished/watched < 60d BEFORE
    unwatched < 60d.
  - Stage 3 (95% -> 92%): lifts 24h/binge/in-progress waits for non-favorites. Favorites
    and protected tags stay protected unless `stage3_delete_favorites=True`. If no
    non-favorite candidate exists, pauses SABnzbd automatically (`sab_paused_by_guardian`)
    and resumes it when disk usage falls below the Stage 3 recovery target.

Safety invariants (all fail-closed):
  - Disabled by default (`MEDIA_SYNC_ENABLE_AUTO_RETENTION=false`).
  - Executing permanent deletions requires ALL explicit operator opt-ins:
      1. `MEDIA_SYNC_ENABLE_AUTO_RETENTION=true`
      2. `MEDIA_SYNC_AUTO_RETENTION_CONFIRM_IRREVERSIBLE=true`
      3. `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true`
      4. `MEDIA_SYNC_DRY_RUN=false` AND `--apply`
  - Operates strictly inside verified non-symlink `allowed_roots` (defaults to `[MEDIA_DIR]`)
    matching the expected filesystem `st_dev`.
  - No repeated per-candidate `plan_sha256` confirmation is required in this explicit
    automatic mode, but EVERY rule (mount, JIT write probe, path/symlink/device/identity,
    initial import age, all-user favorites, tags, active streams/queues, last/single-season
    guard, Maintainerr execution status/exclusions, policy drift) is re-verified immediately
    before each deletion.
  - Bounded `max_per_cycle` (default `1`, max `5`), anti-loop `failed_cooldowns` (default 6h),
    atomic `0600` journal persisted BEFORE each API delete, zero blind `shutil.rmtree`.
  - Last-season / whole-series deletion requires separate `allow_delete_last_season=True`.
  - Disk space is reclaimed IMMEDIATELY via `*arr` API `deleteFiles=true` / `delete_episode_file`
    (irreversible except from separate media backups!). Compare with `sync_season_quarantine.py`,
    which keeps files on the same device (reversible, frees zero disk space until purged).
"""

from __future__ import annotations

import datetime
import os
from pathlib import Path
import time
from typing import Any, Callable, Optional

from .http_client import sanitize_text
from .media_check import FAR_FUTURE, parse_iso_date
from .media_titles import extract_canonical_title, extract_title_number_tokens, matches_title, normalize_title
from .sync_config import SyncSettings
from .sync_media_ops import (
    SEERR_REQUEST_DECLINED,
    extract_seerr_request_seasons,
    has_protected_tag,
    identity_keys,
    match_seerr_request_identity,
    parse_positive_id_str,
    parse_seerr_season_int,
    parse_seerr_status_int,
    path_keys,
    seerr_request_is_active_protection,
)
from .sync_retention import compute_storage_stage

UTC = datetime.timezone.utc
MAINTAINERR_DELETING_ACTIONS: frozenset[int] = frozenset({0, 1, 2, 5})
GRANULARITY_RANK: dict[str, int] = {"season": 0, "movie": 1, "series_last_season": 2}
MAX_AUTO_JOURNAL_ENTRIES = 100
STAGE1_WARNING_COOLDOWN_SEC = 21600.0
WARNING_COOLDOWN_SEC = 3600.0


def _parse_season_int(val: Any) -> Optional[int]:
    return parse_seerr_season_int(val)


def _positive_id_str(val: Any) -> str:
    return parse_positive_id_str(val)


def season_identity_keys(series: dict[str, Any], season_num: int) -> list[str]:
    """Return all keys under which a season may appear in watch states, streams, or Maintainerr."""
    tvdb = str(series.get("tvdbId") or "").strip().lower()
    tmdb = str(series.get("tmdbId") or "").strip().lower()
    keys: list[str] = []
    if tvdb:
        keys.append(f"season:tvdb:{tvdb}:s{season_num}")
    if tmdb:
        keys.append(f"season:tmdb:{tmdb}:s{season_num}")
    return keys


def maintainerr_item_keys(
    item: Optional[dict[str, Any]],
    jf_id_keys: Optional[dict[str, set[str]]] = None,
) -> set[str]:
    """Extract provider, path, and Jellyfin ID keys from Maintainerr media/exclusion payloads."""
    keys: set[str] = set()
    if not isinstance(item, dict):
        return keys

    def _add_provider_ids(pids: Any) -> None:
        if not isinstance(pids, dict):
            return
        for pname in ("tmdb", "tvdb", "imdb"):
            raw = pids.get(pname) or pids.get(pname.capitalize())
            if not raw:
                continue
            vals = raw if isinstance(raw, (list, tuple, set)) else [raw]
            for val in vals:
                clean = str(val).strip().lower()
                if clean:
                    keys.add(f"provider:{pname}:{clean}")

    def _add_jf_id(jf_id: Any) -> None:
        if not jf_id:
            return
        sid = str(jf_id).strip()
        if not sid:
            return
        keys.add(f"jf_id:{sid}")
        if jf_id_keys and sid in jf_id_keys:
            keys.update(jf_id_keys[sid])

    for pname, field in (("tmdb", "tmdbId"), ("tvdb", "tvdbId"), ("imdb", "imdbId")):
        val = item.get(field)
        if val:
            clean = str(val).strip().lower()
            if clean:
                keys.add(f"provider:{pname}:{clean}")

    _add_jf_id(item.get("mediaServerId"))
    _add_jf_id(item.get("parent"))
    if item.get("path"):
        keys.update(path_keys(str(item["path"])))

    media_data = item.get("mediaData")
    if isinstance(media_data, dict):
        _add_jf_id(media_data.get("id"))
        _add_jf_id(media_data.get("parentId"))
        _add_provider_ids(media_data.get("providerIds"))
        if media_data.get("path"):
            keys.update(path_keys(str(media_data["path"])))
        parent_item = media_data.get("parentItem")
        if isinstance(parent_item, dict):
            _add_jf_id(parent_item.get("id"))
            _add_provider_ids(parent_item.get("providerIds"))
            if parent_item.get("path"):
                keys.update(path_keys(str(parent_item["path"])))

    return keys


def expand_stream_keys(
    sessions: list[dict[str, Any]],
    series_keys_by_id: Optional[dict[str, set[str]]] = None,
    jf_id_keys: Optional[dict[str, set[str]]] = None,
) -> tuple[set[str], set[str]]:
    """Extract expanded identity keys (provider, path, dirname, jf_id, series) and normalized names from sessions."""
    active_keys: set[str] = set()
    active_names: set[str] = set()
    s_map = series_keys_by_id or {}
    j_map = jf_id_keys or {}
    for sess in sessions:
        npi = sess.get("NowPlayingItem") if isinstance(sess, dict) else None
        if not isinstance(npi, dict):
            continue
        active_keys.update(identity_keys(npi))
        npi_path = str(npi.get("Path") or "").strip()
        if npi_path:
            active_keys.update(path_keys(npi_path))
            parent_dir = os.path.dirname(os.path.normpath(npi_path))
            if parent_dir and parent_dir != os.path.normpath(npi_path):
                active_keys.update(path_keys(parent_dir))
        for id_field in ("Id", "SeriesId", "SeasonId"):
            raw_id = str(npi.get(id_field) or "").strip()
            if not raw_id:
                continue
            active_keys.add(f"jf_id:{raw_id}")
            if raw_id in s_map:
                active_keys.update(s_map[raw_id])
            if raw_id in j_map:
                active_keys.update(j_map[raw_id])
        for nf in ("SeriesName", "Name"):
            if npi.get(nf):
                active_names.add(normalize_title(str(npi[nf])))
    return active_keys, active_names


def cycle_initial_import_dt(
    events: list[dict[str, Any]],
    delete_event_type: str,
    fallback_dt: datetime.datetime,
) -> datetime.datetime:
    """Return initial import timestamp of the current availability cycle (no upgrade reset)."""
    last_real_delete: Optional[datetime.datetime] = None
    import_dates: list[datetime.datetime] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        dt = parse_iso_date(str(ev.get("date") or ""))
        if dt == FAR_FUTURE:
            continue
        et = ev.get("eventType")
        if et == delete_event_type:
            reason = str((ev.get("data") or {}).get("reason") or "").strip().lower()
            if reason != "upgrade" and (last_real_delete is None or dt > last_real_delete):
                last_real_delete = dt
        elif et == "downloadFolderImported":
            import_dates.append(dt)
    valid = [dt for dt in import_dates if last_real_delete is None or dt >= last_real_delete]
    if not valid:
        return fallback_dt if (fallback_dt != FAR_FUTURE and (last_real_delete is None or fallback_dt >= last_real_delete)) else FAR_FUTURE
    earliest = min(valid)
    if fallback_dt != FAR_FUTURE and (last_real_delete is None or fallback_dt >= last_real_delete):
        return min(earliest, fallback_dt)
    return earliest


def movie_initial_import_dt(movie: dict[str, Any], history_events: Optional[list[dict[str, Any]]]) -> datetime.datetime:
    """Strict initial import date for a movie (NO fallback to movie.added; FAR_FUTURE if missing)."""
    mfile = movie.get("movieFile") if isinstance(movie.get("movieFile"), dict) else {}
    if not movie.get("hasFile"):
        return FAR_FUTURE
    raw_file_dt = parse_iso_date(str(mfile.get("dateAdded") or "")) if mfile.get("dateAdded") else FAR_FUTURE
    if history_events is None:
        return FAR_FUTURE
    if not history_events:
        return raw_file_dt
    return cycle_initial_import_dt(history_events, "movieFileDeleted", raw_file_dt)


def season_initial_import_dt(
    season_files: list[dict[str, Any]],
    episodes: list[dict[str, Any]],
    history_events: Optional[list[dict[str, Any]]],
) -> datetime.datetime:
    """Strict season initial import date = newest episode's initial import (fail-closed if ANY missing)."""
    if not season_files or history_events is None:
        return FAR_FUTURE
    fid_to_eids: dict[int, list[int]] = {}
    for ep in episodes:
        if isinstance(ep, dict) and ep.get("episodeFileId") is not None and ep.get("id") is not None:
            fid_to_eids.setdefault(int(ep["episodeFileId"]), []).append(int(ep["id"]))
    events_by_ep: dict[int, list[dict[str, Any]]] = {}
    for ev in history_events:
        if isinstance(ev, dict) and ev.get("episodeId") is not None:
            events_by_ep.setdefault(int(ev["episodeId"]), []).append(ev)

    dates: list[datetime.datetime] = []
    for ef in season_files:
        if not isinstance(ef, dict):
            return FAR_FUTURE
        raw_dt = parse_iso_date(str(ef.get("dateAdded") or "")) if ef.get("dateAdded") else FAR_FUTURE
        linked = fid_to_eids.get(int(ef["id"]), []) if ef.get("id") is not None else []
        if linked and events_by_ep:
            ep_dts = [
                cycle_initial_import_dt(events_by_ep.get(eid, []), "episodeFileDeleted", raw_dt)
                for eid in linked
            ]
            if any(dt == FAR_FUTURE for dt in ep_dts):
                return FAR_FUTURE
            chosen = max(ep_dts)
        else:
            chosen = raw_dt
        if chosen == FAR_FUTURE:
            return FAR_FUTURE
        dates.append(chosen)
    return max(dates) if dates else FAR_FUTURE


def priority_sort_key(cand: dict[str, Any]) -> tuple[Any, ...]:
    """Deterministic priority sort key matching 3-stage guardian order (lowest first)."""
    import_dt = cand.get("import_dt") or FAR_FUTURE
    import_day = int(import_dt.timestamp() // 86400) if import_dt != FAR_FUTURE else 999999999
    lp = cand.get("last_played")
    lp_ts = int(lp.timestamp()) if isinstance(lp, datetime.datetime) and lp != FAR_FUTURE else 0
    return (
        int(cand["tier"]),
        import_day,
        lp_ts,
        int(GRANULARITY_RANK.get(str(cand.get("kind") or ""), 9)),
        0 if cand.get("maintainerr_queued") else 1,
        -float(cand.get("size_bytes") or 0.0),
    )


def _within(target: Path, base_resolved: Path) -> bool:
    try:
        res = target.resolve()
        return res == base_resolved or base_resolved in res.parents
    except OSError:
        return False


def _validate_allowed_roots(raw_roots: tuple[str, ...], media_dir: str) -> tuple[Optional[list[tuple[Path, int]]], str]:
    roots = [r.strip() for r in raw_roots if r.strip()] if raw_roots else ([media_dir.strip()] if media_dir.strip() else [])
    if not roots:
        return None, "allowed_roots_empty"
    validated: list[tuple[Path, int]] = []
    for raw in roots:
        p = Path(raw)
        if p.is_symlink() or not p.is_dir():
            return None, "allowed_root_missing_or_symlink"
        try:
            rp = p.resolve()
            dev = os.stat(rp).st_dev
        except OSError:
            return None, "allowed_root_stat_failed"
        validated.append((rp, dev))
    return validated, ""


def _path_allowed(raw_path: str, allowed_roots: list[tuple[Path, int]]) -> bool:
    if not raw_path:
        return False
    p = Path(raw_path)
    if p.is_symlink():
        return False
    for root_res, root_dev in allowed_roots:
        if not _within(p, root_res):
            continue
        if p.exists():
            try:
                if os.stat(p.resolve()).st_dev != root_dev:
                    return False
            except OSError:
                return False
        return True
    return False


def _matches_any_term(title: str, terms: set[str]) -> bool:
    nt = normalize_title(title)
    if not nt:
        return False
    return any(t and (normalize_title(t) == nt or matches_title(t, title)) for t in terms)


def _read_watch_state(jellyfin: Any, excluded_usernames: frozenset[str]) -> tuple[Optional[dict[str, Any]], str]:
    users = jellyfin.users()
    if not isinstance(users, list):
        return None, "jellyfin_users_unavailable"
    catalog_items = jellyfin.items(item_types="Movie,Series")
    if not isinstance(catalog_items, list):
        return None, "jellyfin_catalog_unavailable"

    series_keys_by_id: dict[str, set[str]] = {}
    jf_id_keys: dict[str, set[str]] = {}
    jf_movie_ids_by_key: dict[str, set[str]] = {}
    jf_series_ids_by_key: dict[str, set[str]] = {}
    for it in catalog_items:
        if not isinstance(it, dict) or not it.get("Id"):
            continue
        jid = str(it["Id"]).strip()
        ik = identity_keys(it)
        if not jid:
            continue
        jf_id_keys.setdefault(jid, set()).update(ik)
        if str(it.get("Type") or "").strip().lower() == "movie":
            for k in ik:
                jf_movie_ids_by_key.setdefault(k, set()).add(jid)
        else:
            series_keys_by_id[jid] = ik
            for k in ik:
                jf_series_ids_by_key.setdefault(k, set()).add(jid)
    excl = {u.strip().lower() for u in excluded_usernames}
    fav_keys: set[str] = set()
    fav_series_names: set[str] = set()
    watch_by_key: dict[str, dict[str, Any]] = {}
    season_watch: dict[tuple[str, int], dict[str, Any]] = {}
    human_user_count = 0

    def _merge(bucket: dict[str, Any], ud: dict[str, Any], uid: str) -> None:
        if ud.get("Played"):
            bucket["played_count"] += 1
            bucket["played_by"].add(uid)
        if int(ud.get("PlaybackPositionTicks") or 0) > 0:
            bucket["in_progress"] = True
        if ud.get("IsFavorite"):
            bucket["is_favorite"] = True
        lp_raw = str(ud.get("LastPlayedDate") or "")
        if lp_raw:
            lp_dt = parse_iso_date(lp_raw)
            if lp_dt != FAR_FUTURE and (bucket["last_played"] is None or lp_dt > bucket["last_played"]):
                bucket["last_played"] = lp_dt

    def _empty() -> dict[str, Any]:
        return {"played_count": 0, "played_by": set(), "in_progress": False, "is_favorite": False, "last_played": None}

    for user in users:
        if not isinstance(user, dict) or not user.get("Id"):
            return None, "jellyfin_user_malformed"
        uname = str(user.get("Name") or "").strip().lower()
        if uname in excl:
            continue
        policy = user.get("Policy") if isinstance(user.get("Policy"), dict) else {}
        if bool(policy.get("IsDisabled", False)):
            continue
        human_user_count += 1
        uid = str(user["Id"])
        if not hasattr(jellyfin, "user_watch_items"):
            return None, "jellyfin_watch_items_unsupported"
        items = jellyfin.user_watch_items(uid)
        if not isinstance(items, list):
            return None, "jellyfin_watch_items_unavailable"
        # Two-pass indexing so Series entries are always available before Season/Episode items.
        for it in items:
            if not isinstance(it, dict):
                continue
            itype = str(it.get("Type") or "")
            ik = identity_keys(it)
            jf_item_id = str(it.get("Id") or "").strip()
            if itype == "Series" and jf_item_id:
                series_keys_by_id[jf_item_id] = ik
                jf_id_keys.setdefault(jf_item_id, set()).update(ik)
                for k in ik:
                    jf_series_ids_by_key.setdefault(k, set()).add(jf_item_id)
            elif itype == "Movie" and jf_item_id and ik:
                jf_id_keys.setdefault(jf_item_id, set()).update(ik)
                for k in ik:
                    jf_movie_ids_by_key.setdefault(k, set()).add(jf_item_id)

        for it in items:
            if not isinstance(it, dict):
                continue
            itype = str(it.get("Type") or "")
            ud_raw = it.get("UserData")
            if itype in ("Movie", "Series", "Season", "Episode") and not isinstance(ud_raw, dict):
                return None, "jellyfin_userdata_missing"
            ud = ud_raw if isinstance(ud_raw, dict) else {}
            is_fav = bool(ud.get("IsFavorite", False))
            ik = identity_keys(it)
            jf_item_id = str(it.get("Id") or "").strip()

            if itype == "Movie":
                for k in ik:
                    _merge(watch_by_key.setdefault(k, _empty()), ud, uid)
                if is_fav:
                    fav_keys.update(ik)
            elif itype == "Series":
                if is_fav:
                    fav_keys.update(ik)
                    if it.get("Name"):
                        fav_series_names.add(normalize_title(str(it["Name"])))
            elif itype in ("Season", "Episode"):
                sid = str(it.get("SeriesId") or "").strip()
                pkeys = series_keys_by_id.get(sid) or set()
                sname = str(it.get("SeriesName") or "")
                snum_raw = it.get("IndexNumber") if itype == "Season" else it.get("ParentIndexNumber")
                if jf_item_id:
                    jf_id_keys.setdefault(jf_item_id, set()).update(ik | pkeys)
                if is_fav:
                    if not pkeys:
                        return None, "favorite_parent_unresolved"
                    fav_keys.update(ik)
                    fav_keys.update(pkeys)
                    if sname:
                        fav_series_names.add(normalize_title(sname))
                has_watch_signal = bool(
                    ud.get("Played")
                    or int(ud.get("PlaybackPositionTicks") or 0) > 0
                    or str(ud.get("LastPlayedDate") or "").strip()
                )
                snum = _parse_season_int(snum_raw)
                if snum_raw is not None and snum is None:
                    return None, "season_number_invalid"
                if snum_raw is None and has_watch_signal:
                    return None, "season_number_invalid"
                if snum is not None:
                    if jf_item_id:
                        for pk in pkeys:
                            if pk.startswith("provider:tvdb:"):
                                jf_id_keys[jf_item_id].add(f"season:tvdb:{pk.split(':', 2)[2]}:s{snum}")
                            elif pk.startswith("provider:tmdb:"):
                                jf_id_keys[jf_item_id].add(f"season:tmdb:{pk.split(':', 2)[2]}:s{snum}")
                    for sk in pkeys:
                        if sk:
                            _merge(season_watch.setdefault((sk, snum), _empty()), ud, uid)

    if human_user_count == 0:
        return None, "no_active_human_users"

    return {
        "fav_keys": fav_keys,
        "fav_series_names": fav_series_names,
        "watch_by_key": watch_by_key,
        "season_watch": season_watch,
        "series_keys_by_id": series_keys_by_id,
        "jf_id_keys": jf_id_keys,
        "jf_movie_ids_by_key": jf_movie_ids_by_key,
        "jf_series_ids_by_key": jf_series_ids_by_key,
    }, ""


def _read_maintainerr_state(
    maintainerr: Any,
    jf_id_keys: Optional[dict[str, set[str]]] = None,
) -> tuple[Optional[set[str]], dict[str, datetime.datetime], dict[str, list[tuple[int, str]]], bool, str]:
    if not getattr(maintainerr, "configured", False):
        return set(), {}, {}, False, ""
    exec_status = maintainerr.execution_status() if hasattr(maintainerr, "execution_status") else None
    if not isinstance(exec_status, dict) or exec_status.get("processingQueue"):
        return None, {}, {}, False, "maintainerr_busy_or_unavailable"

    keys: set[str] = set()
    zero_rule_groups = False
    has_rule_endpoints = hasattr(maintainerr, "rule_groups") and hasattr(maintainerr, "rule_exclusions")
    if has_rule_endpoints:
        rule_groups = maintainerr.rule_groups()
        if not isinstance(rule_groups, list):
            return None, {}, {}, False, "maintainerr_rule_groups_unavailable"
        if not rule_groups:
            # Maintainerr 3.34.0 returns [] for param-less GET /api/rules/exclusion even when
            # global exclusions exist; defer per-candidate ?mediaServerId=<id> checks cleanly.
            zero_rule_groups = True
        else:
            for rg in rule_groups:
                if not isinstance(rg, dict):
                    return None, {}, {}, False, "maintainerr_rule_groups_malformed"
                rg_id = rg.get("id")
                if type(rg_id) is not int or rg_id <= 0:
                    return None, {}, {}, False, "maintainerr_rule_groups_malformed"
                r_excl = maintainerr.rule_exclusions(rulegroup_id=rg_id)
                if not isinstance(r_excl, list):
                    return None, {}, {}, False, f"maintainerr_rule_exclusions_unavailable:{rg_id}"
                for ex in r_excl:
                    if not isinstance(ex, dict):
                        return None, {}, {}, False, f"maintainerr_rule_exclusions_malformed:{rg_id}"
                    keys.update(maintainerr_item_keys(ex, jf_id_keys))
    else:
        excl = maintainerr.exclusions()
        if not isinstance(excl, list):
            return None, {}, {}, False, "maintainerr_exclusions_unavailable"
        for ex in excl:
            if isinstance(ex, dict):
                keys.update(maintainerr_item_keys(ex, jf_id_keys))

    queued_dates: dict[str, datetime.datetime] = {}
    items_by_key: dict[str, list[tuple[int, str]]] = {}

    if hasattr(maintainerr, "collections_with_media") and hasattr(maintainerr, "all_collection_media"):
        collections = maintainerr.collections_with_media()
        if not isinstance(collections, list):
            return None, {}, {}, False, "maintainerr_collections_unavailable"
        for col in collections:
            if not isinstance(col, dict) or col.get("id") is None:
                continue
            cid = int(col["id"])
            if col.get("isActive") and col.get("arrAction") in MAINTAINERR_DELETING_ACTIONS:
                detailed = maintainerr.all_collection_media(cid)
                if not isinstance(detailed, list):
                    return None, {}, {}, False, f"maintainerr_collection_media_unavailable:{cid}"
                media_items = detailed if detailed else (col.get("media") or [])
                for item in media_items:
                    if not isinstance(item, dict):
                        continue
                    add_dt = parse_iso_date(str(item.get("addDate") or ""))
                    ms_id = str(item.get("mediaServerId") or "")
                    for key in maintainerr_item_keys(item, jf_id_keys):
                        if add_dt != FAR_FUTURE:
                            prev = queued_dates.get(key)
                            if prev is None or add_dt < prev:
                                queued_dates[key] = add_dt
                        if ms_id:
                            items_by_key.setdefault(key, []).append((cid, ms_id))
            if hasattr(maintainerr, "collection_exclusions"):
                page = 1
                seen = 0
                while True:
                    resp = maintainerr.collection_exclusions(cid, page=page, size=500)
                    if not isinstance(resp, dict):
                        return None, {}, {}, False, f"maintainerr_collection_exclusions_unavailable:{cid}"
                    c_items = resp.get("items") or []
                    if not isinstance(c_items, list):
                        return None, {}, {}, False, f"maintainerr_collection_exclusions_malformed:{cid}"
                    if not c_items:
                        break
                    for ex in c_items:
                        if isinstance(ex, dict):
                            keys.update(maintainerr_item_keys(ex, jf_id_keys))
                    seen += len(c_items)
                    total = int(resp.get("totalSize") or 0)
                    if seen >= total:
                        break
                    page += 1

    return keys, queued_dates, items_by_key, zero_rule_groups, ""


def _collect_candidates(
    *,
    radarr: Any,
    sonarr: Any,
    jellyfin: Any,
    maintainerr: Any,
    seerr_requests: Optional[list[dict[str, Any]]],
    settings: SyncSettings,
    allowed_roots: list[tuple[Path, int]],
    active_terms: set[str],
    stage: int,
    cooldowns: dict[str, float],
    now_dt: datetime.datetime,
    now_ts: float,
    allow_delete_last_season: bool,
) -> tuple[Optional[list[dict[str, Any]]], dict[str, int], str]:
    # First-match-wins counters: each skipped item/series increments exactly one bucket (no double-counting).
    stats = {
        "too_young": 0, "missing_import_date": 0, "recent_watch": 0, "favorites": 0,
        "active_stream": 0, "active_download": 0, "binge": 0, "last_season_guarded": 0,
        "unsafe_path": 0, "maintainerr_excluded": 0, "maintainerr_id_unresolved": 0,
        "seerr_active_request": 0, "seerr_id_conflict": 0,
    }
    sessions = jellyfin.sessions()
    if not isinstance(sessions, list):
        return None, stats, "jellyfin_sessions_unavailable"
    watch_data, w_err = _read_watch_state(jellyfin, settings.service_usernames)
    if watch_data is None:
        return None, stats, w_err
    jf_id_keys: dict[str, set[str]] = watch_data.get("jf_id_keys") or {}
    jf_movie_ids_by_key: dict[str, set[str]] = watch_data.get("jf_movie_ids_by_key") or {}
    jf_series_ids_by_key: dict[str, set[str]] = watch_data.get("jf_series_ids_by_key") or {}
    excl_keys, queued_dates, maint_items_by_key, zero_rule_groups, m_err = _read_maintainerr_state(maintainerr, jf_id_keys)
    if excl_keys is None:
        return None, stats, m_err

    # Per-call cache (never persisted across cycles) for 0-rule-group ?mediaServerId=<id> checks.
    ms_excl_cache: dict[str, list[dict[str, Any]]] = {}

    def _check_zero_group_exclusion(cand_keys: set[str], cand_jf_ids: set[str]) -> tuple[str, str]:
        """Return (status, err): status in {'ok', 'excluded', 'unresolved', 'error'}."""
        if not zero_rule_groups:
            return "ok", ""
        if not cand_jf_ids:
            return "unresolved", ""
        for jid in sorted(cand_jf_ids):
            if jid not in ms_excl_cache:
                batch = maintainerr.rule_exclusions(media_server_id=jid)
                if not isinstance(batch, list) or not all(isinstance(x, dict) for x in batch):
                    return "error", "maintainerr_exclusions_unavailable"
                ms_excl_cache[jid] = batch
            for ex in ms_excl_cache[jid]:
                ex_keys = maintainerr_item_keys(ex, jf_id_keys)
                if ex.get("ruleGroupId") is None or (ex_keys & cand_keys):
                    return "excluded", ""
        return "ok", ""

    series_keys_by_id: dict[str, set[str]] = watch_data.get("series_keys_by_id") or {}
    active_keys, active_names = expand_stream_keys(sessions, series_keys_by_id, jf_id_keys)

    fav_keys: set[str] = watch_data["fav_keys"]
    fav_series_names: set[str] = watch_data["fav_series_names"]
    watch_by_key: dict[str, dict[str, Any]] = watch_data["watch_by_key"]
    season_watch: dict[tuple[str, int], dict[str, Any]] = watch_data["season_watch"]

    min_ret_sec = settings.retention_min_days * 86400.0
    inactive_sec = settings.inactive_watch_days * 86400.0
    s2_min_age_sec = settings.storage_stage2_min_age_hours * 3600.0
    allow_fav_del = stage >= 3 and settings.stage3_delete_favorites

    # Validate Seerr request records upfront (fail-closed on malformed structure or TV seasons).
    non_declined_seerr: list[dict[str, Any]] = []
    for req in (seerr_requests or []):
        if not isinstance(req, dict):
            return None, stats, "seerr_request_malformed"
        if parse_seerr_status_int(req.get("status")) == SEERR_REQUEST_DECLINED:
            continue
        req_type = str(req.get("type") or "").strip().lower()
        if req_type not in ("movie", "tv") or not isinstance(req.get("media"), dict):
            return None, stats, "seerr_request_malformed"
        if req_type == "tv" and extract_seerr_request_seasons(req) is None:
            return None, stats, "seerr_request_season_malformed"
        non_declined_seerr.append(req)

    cands: list[dict[str, Any]] = []

    if getattr(radarr, "configured", False):
        movies = radarr.library("/api/v3/movie")
        rtags = radarr.tags()
        if not isinstance(movies, list) or not isinstance(rtags, dict):
            return None, stats, "radarr_library_or_tags_unavailable"
        for m in movies:
            if not isinstance(m, dict) or not m.get("hasFile") or m.get("id") is None:
                continue
            ckey = f"movie:{m['id']}"
            if float(cooldowns.get(ckey) or 0.0) > now_ts:
                continue
            mpath = str(m.get("path") or "")
            mfile = m.get("movieFile") if isinstance(m.get("movieFile"), dict) else {}
            mf_path = str(mfile.get("path") or "")
            if not _path_allowed(mpath, allowed_roots) or (mf_path and not _path_allowed(mf_path, allowed_roots)):
                stats["unsafe_path"] += 1
                continue
            mk = identity_keys(m)
            if mk & excl_keys:
                stats["maintainerr_excluded"] += 1
                continue
            title = str(m.get("title") or f"movie-{m['id']}")
            if (mk & active_keys) or normalize_title(title) in active_names:
                stats["active_stream"] += 1
                continue
            if active_terms and _matches_any_term(title, active_terms):
                stats["active_download"] += 1
                continue
            movie_seerr_block = ""
            for req in non_declined_seerr:
                m_match = match_seerr_request_identity(req, expected_type="movie", target_tmdb=m.get("tmdbId"))
                if m_match in ("conflict", "invalid"):
                    movie_seerr_block = "seerr_id_conflict"
                    break
                if m_match == "match" and seerr_request_is_active_protection(req):
                    movie_seerr_block = "seerr_active_request"
            if movie_seerr_block:
                stats[movie_seerr_block] += 1
                continue
            labels = [rtags.get(int(t), "").strip().lower() for t in (m.get("tags") or []) if str(t).isdigit()]
            is_tag = has_protected_tag(labels, settings.protected_tags)
            w_entries = [watch_by_key[k] for k in mk if k in watch_by_key]
            in_prog = any(w["in_progress"] for w in w_entries)
            played_cnt = sum(w["played_count"] for w in w_entries)
            lps = [w["last_played"] for w in w_entries if isinstance(w["last_played"], datetime.datetime)]
            last_played = max(lps) if lps else None
            is_fav = bool((mk & fav_keys) or any(w["is_favorite"] for w in w_entries))
            if (is_tag or is_fav) and not allow_fav_del:
                stats["favorites"] += 1
                continue

            hist = radarr.movie_history(int(m["id"]))
            if hist is None:
                return None, stats, f"radarr_movie_history_unavailable:{m['id']}"
            import_dt = movie_initial_import_dt(m, hist)
            if import_dt == FAR_FUTURE:
                stats["missing_import_date"] += 1
                continue
            import_age = (now_dt - import_dt).total_seconds()
            never_watched = last_played is None and played_cnt == 0 and not in_prog
            recently_watched = not never_watched and (in_prog or last_played is None or (now_dt - last_played).total_seconds() < inactive_sec)

            if is_tag:
                tier = 11
            elif is_fav:
                tier = 10
            elif import_age >= min_ret_sec and not recently_watched:
                tier = 1 if never_watched else 3
            elif stage >= 2 and import_age >= s2_min_age_sec and not in_prog:
                tier = 7 if never_watched else 5
            elif stage >= 3:
                tier = 9
            else:
                if import_age < min_ret_sec:
                    stats["too_young"] += 1
                if recently_watched:
                    stats["recent_watch"] += 1
                continue

            if zero_rule_groups:
                m_jf_ids = {jid for k in mk for jid in jf_movie_ids_by_key.get(k, ())}
                z_stat, z_err = _check_zero_group_exclusion(mk, m_jf_ids)
                if z_stat == "error":
                    return None, stats, z_err
                if z_stat == "unresolved":
                    stats["maintainerr_id_unresolved"] += 1
                    continue
                if z_stat == "excluded":
                    stats["maintainerr_excluded"] += 1
                    continue

            mfile = m.get("movieFile") if isinstance(m.get("movieFile"), dict) else {}
            size_b = float(m.get("sizeOnDisk") or mfile.get("size") or 0.0)
            m_maint_refs = sorted({ref for k in mk for ref in maint_items_by_key.get(k, ())})
            m_queued = any(k in queued_dates for k in mk)
            cands.append({
                "kind": "movie", "cand_key": ckey, "service": "radarr", "id": int(m["id"]),
                "tmdb_id": m.get("tmdbId"), "tvdb_id": None, "title": sanitize_text(title),
                "path": sanitize_text(mpath), "identity_keys": sorted(mk),
                "import_dt": import_dt, "last_played": last_played, "tier": tier,
                "size_bytes": size_b, "season_number": None, "episode_file_ids": [],
                "maintainerr_queued": m_queued, "maintainerr_refs": m_maint_refs,
            })

    if getattr(sonarr, "configured", False):
        series_list = sonarr.library("/api/v3/series")
        stags = sonarr.tags()
        if not isinstance(series_list, list) or not isinstance(stags, dict):
            return None, stats, "sonarr_library_or_tags_unavailable"
        for s in series_list:
            if not isinstance(s, dict) or s.get("id") is None:
                continue
            sid = int(s["id"])
            title = str(s.get("title") or f"series-{sid}")
            spath = str(s.get("path") or "")
            sk = identity_keys(s)
            if sk & excl_keys:
                stats["maintainerr_excluded"] += 1
                continue
            if (sk & active_keys) or normalize_title(title) in active_names:
                stats["active_stream"] += 1
                continue
            if active_terms and _matches_any_term(title, active_terms):
                stats["active_download"] += 1
                continue
            labels = [stags.get(int(t), "").strip().lower() for t in (s.get("tags") or []) if str(t).isdigit()]
            ser_tag = has_protected_tag(labels, settings.protected_tags)
            ser_fav = bool((sk & fav_keys) or normalize_title(title) in fav_series_names)
            if (ser_tag or ser_fav) and not allow_fav_del:
                stats["favorites"] += 1
                continue

            efiles = sonarr.episode_files(sid)
            episodes = sonarr.episodes(sid)
            s_hist = sonarr.series_import_history(sid)
            if not isinstance(efiles, list) or not isinstance(episodes, list) or s_hist is None:
                return None, stats, f"sonarr_series_data_unavailable:{sid}"
            if not efiles:
                continue

            by_season: dict[int, list[dict[str, Any]]] = {}
            season_malformed = False
            for ef in efiles:
                if not isinstance(ef, dict) or ef.get("id") is None:
                    continue
                snum_val = _parse_season_int(ef.get("seasonNumber"))
                if snum_val is None:
                    season_malformed = True
                    break
                by_season.setdefault(snum_val, []).append(ef)
            if season_malformed:
                stats["missing_import_date"] += 1
                continue

            def _sw(snum: int) -> dict[str, Any]:
                out = {"played_count": 0, "in_progress": False, "is_favorite": False, "last_played": None}
                for key in sk:
                    ent = season_watch.get((key, snum))
                    if not ent:
                        continue
                    out["played_count"] += ent["played_count"]
                    out["in_progress"] = out["in_progress"] or ent["in_progress"]
                    out["is_favorite"] = out["is_favorite"] or ent["is_favorite"]
                    lp = ent["last_played"]
                    if isinstance(lp, datetime.datetime) and (out["last_played"] is None or lp > out["last_played"]):
                        out["last_played"] = lp
                return out

            monitored_seasons: set[int] = set()
            for sn in s.get("seasons") or []:
                if not isinstance(sn, dict):
                    continue
                sn_num = _parse_season_int(sn.get("seasonNumber"))
                if sn_num is None:
                    season_malformed = True
                    break
                if sn.get("monitored") and sn_num > 0:
                    monitored_seasons.add(sn_num)
            if season_malformed:
                stats["missing_import_date"] += 1
                continue
            matched_tv_reqs: list[dict[str, Any]] = []
            seerr_seasons: set[int] = set()
            tv_id_conflict = False
            for req in non_declined_seerr:
                s_match = match_seerr_request_identity(
                    req,
                    expected_type="tv",
                    target_tmdb=s.get("tmdbId"),
                    target_tvdb=s.get("tvdbId"),
                )
                if s_match in ("conflict", "invalid"):
                    tv_id_conflict = True
                    break
                if s_match == "match":
                    matched_tv_reqs.append(req)
                    req_s = extract_seerr_request_seasons(req)
                    if req_s:
                        seerr_seasons.update(req_s)
            if tv_id_conflict:
                stats["seerr_id_conflict"] += 1
                continue
            all_snums = sorted(set(by_season) | monitored_seasons)

            for snum, sfiles in sorted(by_season.items()):
                if not _path_allowed(spath, allowed_roots) or not all(
                    bool(ef.get("path")) and _path_allowed(str(ef["path"]), allowed_roots) for ef in sfiles
                ):
                    stats["unsafe_path"] += 1
                    continue
                if any(seerr_request_is_active_protection(req, target_season=snum) for req in matched_tv_reqs):
                    stats["seerr_active_request"] += 1
                    continue
                sw = _sw(snum)
                season_fav = ser_fav or sw["is_favorite"]
                if (ser_tag or season_fav) and not allow_fav_del:
                    stats["favorites"] += 1
                    continue
                import_dt = season_initial_import_dt(sfiles, episodes, s_hist)
                if import_dt == FAR_FUTURE:
                    stats["missing_import_date"] += 1
                    continue
                import_age = (now_dt - import_dt).total_seconds()
                never_watched = sw["last_played"] is None and sw["played_count"] == 0 and not sw["in_progress"]
                earlier_active = bool(
                    never_watched
                    and any(
                        prev < snum and prev > 0 and (
                            _sw(prev)["in_progress"]
                            or (isinstance(_sw(prev)["last_played"], datetime.datetime) and (now_dt - _sw(prev)["last_played"]).total_seconds() < inactive_sec)
                            or (_sw(prev)["played_count"] > 0 and _sw(prev)["last_played"] is None)
                        )
                        for prev in all_snums
                    )
                )
                recently_watched = not never_watched and (sw["in_progress"] or sw["last_played"] is None or (now_dt - sw["last_played"]).total_seconds() < inactive_sec)
                is_single = any(o != snum for o in by_season) or any(o != snum for o in monitored_seasons) or any(o != snum for o in seerr_seasons)
                if not is_single and not allow_delete_last_season:
                    stats["last_season_guarded"] += 1
                    continue
                kind = "season" if is_single else "series_last_season"
                ckey = f"season:{sid}:{snum}" if is_single else f"series:{sid}"
                if float(cooldowns.get(ckey) or 0.0) > now_ts:
                    continue

                if ser_tag:
                    tier = 11
                elif season_fav:
                    tier = 10
                elif import_age >= min_ret_sec and not earlier_active and not recently_watched:
                    tier = 0 if (is_single and never_watched) else (1 if never_watched else (2 if is_single else 3))
                elif stage >= 2 and import_age >= s2_min_age_sec and not sw["in_progress"] and not earlier_active:
                    tier = 6 if (is_single and never_watched) else (7 if never_watched else (4 if is_single else 5))
                elif stage >= 3:
                    tier = 8 if is_single else 9
                else:
                    if import_age < min_ret_sec:
                        stats["too_young"] += 1
                    if earlier_active:
                        stats["binge"] += 1
                    if recently_watched:
                        stats["recent_watch"] += 1
                    continue

                size_b = sum(float(ef.get("size") or 0.0) for ef in sfiles)
                s_match_keys = set(sk) | set(season_identity_keys(s, snum))
                if zero_rule_groups:
                    s_jf_ids = {jid for k in sk for jid in jf_series_ids_by_key.get(k, ())}
                    season_key_set = set(season_identity_keys(s, snum))
                    for jid, jkeys in jf_id_keys.items():
                        if jkeys & season_key_set:
                            s_jf_ids.add(jid)
                    z_stat, z_err = _check_zero_group_exclusion(s_match_keys, s_jf_ids)
                    if z_stat == "error":
                        return None, stats, z_err
                    if z_stat == "unresolved":
                        stats["maintainerr_id_unresolved"] += 1
                        continue
                    if z_stat == "excluded":
                        stats["maintainerr_excluded"] += 1
                        continue
                s_maint_refs = sorted({ref for k in s_match_keys for ref in maint_items_by_key.get(k, ())})
                s_queued = any(k in queued_dates for k in s_match_keys)
                cands.append({
                    "kind": kind, "cand_key": ckey, "service": "sonarr", "id": sid,
                    "tmdb_id": s.get("tmdbId"), "tvdb_id": s.get("tvdbId"), "title": sanitize_text(title),
                    "path": sanitize_text(spath), "identity_keys": sorted(sk),
                    "import_dt": import_dt, "last_played": sw["last_played"], "tier": tier,
                    "size_bytes": size_b, "season_number": snum if is_single else None,
                    "episode_file_ids": sorted(int(ef["id"]) for ef in sfiles),
                    "maintainerr_queued": s_queued, "maintainerr_refs": s_maint_refs,
                })

    cands.sort(key=priority_sort_key)
    return cands, stats, ""


def _purge_sab_slots_for_title(sab: Any, sab_queue: Optional[dict[str, Any]], title: str) -> None:
    if not getattr(sab, "configured", False) or not hasattr(sab, "delete_queue_item"):
        return
    if not isinstance(sab_queue, dict) or not title.strip():
        return
    slots = sab_queue.get("slots") or []
    if not isinstance(slots, list):
        return
    target_tokens = extract_title_number_tokens(extract_canonical_title(title))
    for slot in slots:
        if not isinstance(slot, dict) or not slot.get("nzo_id"):
            continue
        fname = str(slot.get("filename") or "")
        if not fname:
            continue
        if matches_title(title, fname) and extract_title_number_tokens(extract_canonical_title(fname)) == target_tokens:
            sab.delete_queue_item(str(slot["nzo_id"]), del_files=False)


def run_auto_retention_task(
    *,
    radarr: Any,
    sonarr: Any,
    jellyfin: Any,
    maintainerr: Any,
    seerr: Any,
    sab: Any,
    guard: Any,
    settings: SyncSettings,
    seerr_requests: Optional[list[dict[str, Any]]],
    total_bytes: Optional[int],
    used_bytes: Optional[int],
    active_terms: Optional[set[str]],
    guardian_state: dict[str, Any],
    journal: Optional[list[dict[str, Any]]] = None,
    persist_state_fn: Optional[Callable[[], bool]] = None,
    apply_actions: bool = False,
    now_dt: Optional[datetime.datetime] = None,
    now_ts: float = 0.0,
    sab_queue: Optional[dict[str, Any]] = None,
    refresh_active_terms_fn: Optional[Callable[[], Optional[set[str]]]] = None,
    refresh_seerr_requests_fn: Optional[Callable[[], Optional[list[dict[str, Any]]]]] = None,
) -> dict[str, Any]:
    """Run one fail-closed cycle of the opt-in automatic 3-stage retention guardian."""
    confirmed = bool(
        apply_actions
        and not settings.dry_run
        and settings.retention_delete_enabled
        and settings.enable_auto_retention
        and settings.auto_retention_confirm_irreversible
    )
    res: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not confirmed,
        "blocked": False,
        "partial_failure": False,
        "mode": "automatic_permanent_arr_delete",
        "reclaims_disk_immediately": True,
        "stage": int(guardian_state.get("emergency_stage") or 0),
        "used_pct": 0.0,
        "target_pct": settings.storage_stage1_target_pct,
        "pause_downloader": False,
        "resumed_downloader": False,
        "proposals": [],
        "deleted": [],
        "stats": {},
        "errors": [],
    }
    if not getattr(jellyfin, "configured", False) or (not getattr(radarr, "configured", False) and not getattr(sonarr, "configured", False)):
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "required_services_not_configured"})
        return res
    if active_terms is None or not isinstance(active_terms, set):
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "active_queue_unavailable"})
        return res
    if total_bytes is None or used_bytes is None or total_bytes <= 0 or used_bytes < 0:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "disk_usage_unavailable"})
        return res
    if getattr(seerr, "configured", False) and (not isinstance(seerr_requests, list) or not all(isinstance(x, dict) for x in seerr_requests)):
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "seerr_requests_unavailable"})
        return res

    m_ok, _m_errs = guard.verify_integrity()
    if not m_ok:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "mount_guard_failed"})
        return res
    allowed_roots, r_err = _validate_allowed_roots(settings.auto_retention_allowed_roots, settings.media_dir)
    if allowed_roots is None:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": r_err})
        return res

    used_pct = min(100.0, (used_bytes / float(total_bytes)) * 100.0)
    prev_stage = max(0, min(3, int(guardian_state.get("emergency_stage") or 0)))
    stage, target_pct = compute_storage_stage(used_pct, prev_stage, settings)
    if confirmed:
        guardian_state["emergency_stage"] = stage
        guardian_state["emergency_active"] = stage > 0
    res.update({"stage": stage, "used_pct": round(used_pct, 2), "target_pct": target_pct})

    if stage < 3 and guardian_state.get("sab_paused_by_guardian"):
        if confirmed and getattr(sab, "configured", False) and sab.resume():
            guardian_state["sab_paused_by_guardian"] = False
            res["resumed_downloader"] = True
            if persist_state_fn is not None:
                persist_state_fn()
        elif not confirmed:
            res["pause_downloader"] = False
    if stage <= 0:
        if confirmed and prev_stage > 0:
            guardian_state["last_exhausted_warn_stage"] = 0
        if persist_state_fn is not None and prev_stage > 0 and confirmed:
            persist_state_fn()
        return res

    cur_now = now_dt or datetime.datetime.now(UTC)
    ts = now_ts if now_ts > 0 else time.time()
    cooldowns = guardian_state.setdefault("failed_cooldowns", {})
    for ck in [k for k, until in cooldowns.items() if float(until or 0.0) <= ts]:
        cooldowns.pop(ck, None)

    cands, stats, err = _collect_candidates(
        radarr=radarr, sonarr=sonarr, jellyfin=jellyfin, maintainerr=maintainerr,
        seerr_requests=seerr_requests, settings=settings, allowed_roots=allowed_roots,
        active_terms=active_terms, stage=stage, cooldowns=cooldowns,
        now_dt=cur_now, now_ts=ts,
        allow_delete_last_season=settings.auto_retention_allow_delete_last_season,
    )
    res["stats"] = stats
    if cands is None:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": err})
        return res

    max_del = max(1, min(5, int(settings.auto_retention_max_per_cycle)))
    selected = cands[:max_del]
    res["proposals"] = [
        {
            "kind": c["kind"], "service": c["service"], "id": c["id"], "title": c["title"],
            "season_number": c["season_number"], "tier": c["tier"],
            "initial_import_at": c["import_dt"].isoformat(),
            "size_bytes": int(c["size_bytes"]),
        }
        for c in selected
    ]

    latest_stats = stats

    def _handle_exhausted_or_pause() -> None:
        if stage >= 3:
            res["pause_downloader"] = True
            if confirmed and getattr(sab, "configured", False) and not guardian_state.get("sab_paused_by_guardian"):
                if sab.pause():
                    guardian_state["sab_paused_by_guardian"] = True
                    if persist_state_fn is not None:
                        persist_state_fn()
        last_warn = float(guardian_state.get("last_exhausted_warn_ts") or 0.0)
        last_warn_stage = int(guardian_state.get("last_exhausted_warn_stage") or 0)
        cooldown = STAGE1_WARNING_COOLDOWN_SEC if stage == 1 else WARNING_COOLDOWN_SEC
        if stage > last_warn_stage or (ts - last_warn) >= cooldown:
            trig = (
                settings.storage_stage1_trigger_pct
                if stage == 1
                else (settings.storage_stage2_trigger_pct if stage == 2 else settings.storage_stage3_trigger_pct)
            )
            tgt = (
                settings.storage_stage1_target_pct
                if stage == 1
                else (settings.storage_stage2_target_pct if stage == 2 else settings.storage_stage3_target_pct)
            )
            res["exhausted_alert"] = {
                "stage": stage,
                "used_pct": round(used_pct, 1),
                "trigger_pct": trig,
                "target_pct": tgt,
                "sab_paused": bool(guardian_state.get("sab_paused_by_guardian")),
                "delete_failed": not bool(res.get("ok", True)),
                "stats": latest_stats,
            }
            if confirmed:
                guardian_state["last_exhausted_warn_ts"] = ts
                guardian_state["last_exhausted_warn_stage"] = stage
                if persist_state_fn is not None:
                    persist_state_fn()

    if not cands:
        _handle_exhausted_or_pause()
        return res

    if apply_actions and not confirmed:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "irreversible_confirmation_required"})
        return res
    if not confirmed:
        return res

    m_ok_pre, _ = guard.verify_integrity()
    if not m_ok_pre:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "jit_guard_failed_before_delete"})
        return res
    jit_ok, _ = guard.jit_write_probe()
    if not jit_ok:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "jit_write_probe_failed"})
        return res

    for cand in selected:
        # Re-verify ALL protections via HTTP first, then verify mount integrity and JIT probe immediately before journaling/deleting.
        jit_now_dt = now_dt if now_dt is not None else datetime.datetime.now(UTC)
        jit_now_ts = now_ts if now_ts > 0 else time.time()
        jit_active_terms = active_terms
        if refresh_active_terms_fn is not None:
            refreshed_terms = refresh_active_terms_fn()
            if not isinstance(refreshed_terms, set):
                res.update({"ok": False, "blocked": True, "reason": "jit_recheck_failed:active_queue_unavailable"})
                break
            jit_active_terms = refreshed_terms
        jit_seerr_requests = seerr_requests
        if getattr(seerr, "configured", False) and refresh_seerr_requests_fn is not None:
            refreshed_seerr = refresh_seerr_requests_fn()
            if not isinstance(refreshed_seerr, list) or not all(isinstance(x, dict) for x in refreshed_seerr):
                res.update({"ok": False, "blocked": True, "reason": "jit_recheck_failed:seerr_requests_unavailable"})
                break
            jit_seerr_requests = refreshed_seerr
        re_cands, _re_stats, re_err = _collect_candidates(
            radarr=radarr, sonarr=sonarr, jellyfin=jellyfin, maintainerr=maintainerr,
            seerr_requests=jit_seerr_requests, settings=settings, allowed_roots=allowed_roots,
            active_terms=jit_active_terms, stage=stage, cooldowns=cooldowns,
            now_dt=jit_now_dt, now_ts=jit_now_ts,
            allow_delete_last_season=settings.auto_retention_allow_delete_last_season,
        )
        if re_cands is None:
            res.update({"ok": False, "blocked": True, "reason": f"jit_recheck_failed:{re_err}"})
            break
        if isinstance(_re_stats, dict):
            latest_stats = _re_stats
        m_ok_jit, _ = guard.verify_integrity()
        if not m_ok_jit:
            res.update({"ok": False, "blocked": True, "reason": "jit_guard_failed_before_delete"})
            break
        live_match = next(
            (
                x for x in re_cands
                if x["cand_key"] == cand["cand_key"]
                and x["identity_keys"] == cand["identity_keys"]
                and x["kind"] == cand["kind"]
                and x["episode_file_ids"] == cand["episode_file_ids"]
                and x["import_dt"] == cand["import_dt"]
                and x["tier"] == cand["tier"]
            ),
            None,
        )
        if live_match is None:
            res["errors"].append(f"policy_drifted_before_delete:{cand['cand_key']}")
            continue

        j_ok_jit, _ = guard.jit_write_probe()
        if not j_ok_jit:
            res.update({"ok": False, "blocked": True, "reason": "jit_guard_failed_before_delete"})
            break

        j_entry = {
            "timestamp": ts, "scope": "permanent_arr_delete", "stage": stage, "tier": live_match["tier"],
            "service": live_match["service"], "kind": live_match["kind"], "id": live_match["id"],
            "season_number": live_match["season_number"], "title": live_match["title"],
            "path": live_match["path"], "initial_import_at": live_match["import_dt"].isoformat(),
            "status": "in_progress",
        }
        if journal is not None:
            journal.append(j_entry)
            if len(journal) > MAX_AUTO_JOURNAL_ENTRIES:
                del journal[:-MAX_AUTO_JOURNAL_ENTRIES]
        if persist_state_fn is not None and not persist_state_fn():
            j_entry["status"] = "aborted_journal_persist"
            res.update({"ok": False, "blocked": True, "reason": "journal_persist_failed"})
            break

        m_ok_post_journal, _ = guard.verify_integrity()
        if not m_ok_post_journal:
            j_entry["status"] = "aborted_mount_guard"
            res.update({"ok": False, "blocked": True, "reason": "jit_guard_failed_before_delete"})
            if persist_state_fn is not None:
                persist_state_fn()
            break

        deleted_ok = False
        if live_match["kind"] == "movie":
            deleted_ok = bool(radarr.delete_movie(live_match["id"], delete_files=True))
        elif live_match["kind"] == "season":
            if not sonarr.unmonitor_season(live_match["id"], int(live_match["season_number"])):
                unmon_m_ok, _ = guard.verify_integrity()
                if not unmon_m_ok:
                    j_entry["status"] = "aborted_mount_guard"
                    res.update({"ok": False, "blocked": True, "reason": "jit_guard_failed_before_delete"})
                    if persist_state_fn is not None:
                        persist_state_fn()
                    break
                res["errors"].append(f"unmonitor_season_failed:{live_match['cand_key']}")
                j_entry["status"] = "failed"
                cooldowns[live_match["cand_key"]] = ts + settings.auto_retention_failed_cooldown_sec
                res["ok"] = False
                if persist_state_fn is not None:
                    persist_state_fn()
                continue
            del_cnt = 0
            mount_aborted = False
            for fid in live_match["episode_file_ids"]:
                ep_m_ok, _ = guard.verify_integrity()
                if not ep_m_ok:
                    mount_aborted = True
                    break
                if sonarr.delete_episode_file(fid):
                    del_cnt += 1
            if mount_aborted:
                if del_cnt > 0:
                    j_entry["status"] = "partial_failure"
                    res["partial_failure"] = True
                    res["errors"].append(f"partial_episode_delete:{live_match['cand_key']}:{del_cnt}/{len(live_match['episode_file_ids'])}")
                else:
                    j_entry["status"] = "aborted_mount_guard"
                res.update({"ok": False, "blocked": True, "reason": "jit_guard_failed_before_delete"})
                if persist_state_fn is not None:
                    persist_state_fn()
                break
            deleted_ok = del_cnt == len(live_match["episode_file_ids"])
            if 0 < del_cnt < len(live_match["episode_file_ids"]):
                j_entry["status"] = "partial_failure"
                res["partial_failure"] = True
                res["errors"].append(f"partial_episode_delete:{live_match['cand_key']}:{del_cnt}/{len(live_match['episode_file_ids'])}")
        else:
            deleted_ok = bool(sonarr.delete_series(live_match["id"], delete_files=True))

        if not deleted_ok:
            if j_entry["status"] == "in_progress":
                j_entry["status"] = "failed"
            cooldowns[live_match["cand_key"]] = ts + settings.auto_retention_failed_cooldown_sec
            res["ok"] = False
            res["errors"].append(f"delete_failed:{live_match['cand_key']}")
            if persist_state_fn is not None:
                persist_state_fn()
            continue

        j_entry["status"] = "deleted"
        res["deleted"].append({"kind": live_match["kind"], "service": live_match["service"], "id": live_match["id"], "season_number": live_match["season_number"], "title": live_match["title"]})

        # Cross-service cleanup (no blind rmtree!)
        if live_match["kind"] in ("movie", "series_last_season"):
            _purge_sab_slots_for_title(sab, sab_queue, live_match["title"])
        for cid, ms_id in live_match.get("maintainerr_refs") or ():
            if getattr(maintainerr, "configured", False) and hasattr(maintainerr, "remove_from_collection"):
                if not maintainerr.remove_from_collection(cid, ms_id):
                    res["errors"].append(f"maintainerr_remove_failed:{cid}:{ms_id}")
        if getattr(seerr, "configured", False) and isinstance(jit_seerr_requests, list):
            expected_type = "movie" if live_match["kind"] == "movie" else "tv"
            deleted_req_ids: set[str] = set()
            deleted_media_ids: set[str] = set()
            for req in jit_seerr_requests:
                if not isinstance(req, dict) or parse_seerr_status_int(req.get("status")) == SEERR_REQUEST_DECLINED:
                    continue
                if match_seerr_request_identity(
                    req,
                    expected_type=expected_type,
                    target_tmdb=live_match["tmdb_id"],
                    target_tvdb=live_match["tvdb_id"] if expected_type == "tv" else None,
                ) != "match":
                    continue
                rm = req.get("media") if isinstance(req.get("media"), dict) else {}
                if live_match["kind"] == "season":
                    rs = extract_seerr_request_seasons(req)
                    target_snum = _parse_season_int(live_match["season_number"])
                    req_id_str = _positive_id_str(req.get("id"))
                    if rs is not None and target_snum is not None and rs == {target_snum} and req_id_str and req_id_str not in deleted_req_ids:
                        deleted_req_ids.add(req_id_str)
                        seerr.delete_request(req["id"])
                elif live_match["kind"] in ("movie", "series_last_season"):
                    media_id_str = _positive_id_str(rm.get("id"))
                    if media_id_str and media_id_str not in deleted_media_ids:
                        deleted_media_ids.add(media_id_str)
                        seerr.delete_media(rm["id"])
        if hasattr(jellyfin, "trigger_refresh"):
            post_m_ok, _ = guard.verify_integrity()
            if post_m_ok:
                jellyfin.trigger_refresh()
            else:
                res["refresh_suppressed_mount_guard"] = True
                if persist_state_fn is not None:
                    persist_state_fn()
                break
        if persist_state_fn is not None:
            persist_state_fn()
    if not res["deleted"] and not res.get("blocked"):
        _handle_exhausted_or_pause()
    return res
