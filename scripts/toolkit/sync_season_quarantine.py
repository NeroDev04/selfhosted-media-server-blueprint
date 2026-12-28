"""Optional, fail-closed season-level retention with atomic same-device quarantine & restore.

Safety guarantees:
  - Disabled by default (`MEDIA_SYNC_ENABLE_SEASON_QUARANTINE=false`).
  - Quarantine-first (reversible): moves verified individual regular files atomically
    within the same filesystem (`os.rename`, same `st_dev`) into `quarantine_dir/<plan_id>/`
    after persisting both the `0600` manifest AND daemon journal atomically.
  - Never deletes an entire series, never runs silent recursive deletes (`shutil.rmtree`).
  - Protects: latest season, single-season series, min age since initial import,
    protected series tags, favorites across ALL non-service Jellyfin users,
    active playback sessions, active download/import queues, and healthy disk usage.
  - Fails closed if ANY required API snapshot, mount check, device match, or file check
    is missing, stale, symlinked, or drifted.
  - Re-verifies every rule immediately BEFORE each file move.
  - Irreversible purge requires a SEPARATE opt-in flag (`purge_enabled=True`) AND a
    matching `purge_confirm_hash` bound to the exact manifest files (unlinks listed files only).
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Callable, Optional

from .http_client import sanitize_text
from .media_check import FAR_FUTURE, parse_iso_date
from .media_titles import matches_title, normalize_title
from .sync_config import SyncSettings
from .sync_media_ops import has_protected_tag, identity_keys
from .sync_retention import compute_storage_stage

MAX_JOURNAL_ENTRIES = 50
UTC = datetime.timezone.utc


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _write_json_atomic(path: Path, data: Any) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.tmp-", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
        return True
    except OSError:
        return False


def _within(target: Path, base_resolved: Path) -> bool:
    try:
        resolved = target.resolve()
        return resolved == base_resolved or base_resolved in resolved.parents
    except OSError:
        return False


def _matches_any_title(candidate: str, titles: set[str]) -> bool:
    nc = normalize_title(candidate)
    if not nc:
        return False
    return any(t and (normalize_title(t) == nc or matches_title(t, candidate)) for t in titles)


def _fetch_favorite_episode_and_series_ids(
    jellyfin: Any,
    excluded_usernames: frozenset[str],
) -> tuple[Optional[set[str]], Optional[set[str]], str]:
    """Read favorites across ALL non-service Jellyfin users (fail-closed on any missing API)."""
    if not getattr(jellyfin, "configured", False):
        return None, None, "jellyfin_not_configured"
    users = jellyfin.users()
    if not isinstance(users, list):
        return None, None, "jellyfin_users_unavailable"
    excl = {u.strip().lower() for u in excluded_usernames}
    fav_ep_keys: set[str] = set()
    fav_series_names: set[str] = set()
    human_user_count = 0
    for user in users:
        if not isinstance(user, dict) or not user.get("Id"):
            return None, None, "jellyfin_user_malformed"
        uname = str(user.get("Name") or "").strip().lower()
        if uname in excl:
            continue
        policy = user.get("Policy") if isinstance(user.get("Policy"), dict) else {}
        if bool(policy.get("IsDisabled", False)):
            continue
        human_user_count += 1
        uid = str(user["Id"])
        ep_favs = jellyfin.user_episode_favorites(uid)
        item_favs = jellyfin.user_favorites(uid)
        if not isinstance(ep_favs, list) or not isinstance(item_favs, list):
            return None, None, "jellyfin_favorites_unavailable"
        for ef in ep_favs:
            if isinstance(ef, dict):
                fav_ep_keys.update(identity_keys(ef))
                if ef.get("Id"):
                    fav_ep_keys.add(f"id:{ef['Id']}")
                if ef.get("SeriesName"):
                    fav_series_names.add(normalize_title(str(ef["SeriesName"])))
        for it in item_favs:
            if isinstance(it, dict):
                fav_ep_keys.update(identity_keys(it))
                if it.get("Name"):
                    fav_series_names.add(normalize_title(str(it["Name"])))
    if human_user_count == 0:
        return None, None, "no_active_human_users"
    return fav_ep_keys, fav_series_names, ""


def _validate_dirs(media_dir: str, quarantine_dir: str) -> tuple[Optional[Path], Optional[Path], Optional[int], str]:
    if not media_dir or not quarantine_dir:
        return None, None, None, "media_or_quarantine_dir_not_set"
    m_path = Path(media_dir)
    q_path = Path(quarantine_dir)
    if m_path.is_symlink() or not m_path.is_dir():
        return None, None, None, "media_dir_missing_or_symlink"
    if q_path.is_symlink() or not q_path.is_dir():
        return None, None, None, "quarantine_dir_missing_or_symlink"
    m_res = m_path.resolve()
    q_res = q_path.resolve()
    if q_res == m_res or _within(q_res, m_res) or _within(m_res, q_res):
        return None, None, None, "quarantine_and_media_dirs_must_not_overlap"
    try:
        m_dev = os.stat(m_res).st_dev
        q_dev = os.stat(q_res).st_dev
    except OSError:
        return None, None, None, "dir_stat_failed"
    if m_dev != q_dev:
        return None, None, None, "quarantine_requires_same_device_as_media_dir"
    return m_res, q_res, m_dev, ""


def _plan_candidates(
    *,
    sonarr: Any,
    jellyfin: Any,
    settings: SyncSettings,
    media_res: Path,
    quarantine_res: Path,
    media_dev: int,
    stage: int,
    total_bytes: int,
    used_bytes: int,
    active_terms: set[str],
    now_dt: datetime.datetime,
    keep_latest_season: bool,
) -> tuple[Optional[list[dict[str, Any]]], str, int]:
    sessions = jellyfin.sessions()
    if not isinstance(sessions, list):
        return None, "jellyfin_sessions_unavailable", 0
    fav_keys, fav_series_names, fav_err = _fetch_favorite_episode_and_series_ids(jellyfin, settings.service_usernames)
    if fav_keys is None or fav_series_names is None:
        return None, fav_err, 0

    active_keys: set[str] = set()
    active_series_names: set[str] = set()
    for sess in sessions:
        npi = sess.get("NowPlayingItem") if isinstance(sess, dict) else None
        if isinstance(npi, dict):
            active_keys.update(identity_keys(npi))
            for nf in ("SeriesName", "Name"):
                if npi.get(nf):
                    active_series_names.add(normalize_title(str(npi[nf])))

    series_list = sonarr.library("/api/v3/series")
    tag_map = sonarr.tags()
    if not isinstance(series_list, list) or not isinstance(tag_map, dict):
        return None, "sonarr_series_or_tags_unavailable", 0

    candidates: list[dict[str, Any]] = []
    protected_count = 0
    server_url = sanitize_text(str(getattr(sonarr, "base_url", "") or ""))
    min_age_sec = (
        settings.retention_min_days * 86400
        if stage == 1
        else (settings.storage_stage2_min_age_hours * 3600 if stage == 2 else 0)
    )

    for series in series_list:
        if not isinstance(series, dict) or series.get("id") is None:
            continue
        sid = int(series["id"])
        stitle = sanitize_text(str(series.get("title") or f"series-{sid}"))
        labels = [tag_map.get(int(t), "").strip().lower() for t in (series.get("tags") or []) if str(t).isdigit()]
        if has_protected_tag(labels, settings.protected_tags):
            protected_count += 1
            continue
        if identity_keys(series) & active_keys or identity_keys(series) & fav_keys:
            protected_count += 1
            continue
        if normalize_title(stitle) in fav_series_names or normalize_title(stitle) in active_series_names:
            protected_count += 1
            continue
        if active_terms and _matches_any_title(stitle, active_terms):
            protected_count += 1
            continue

        episodes = sonarr.episodes(sid)
        ep_files = sonarr.episode_files(sid)
        if not isinstance(episodes, list) or not isinstance(ep_files, list):
            return None, f"sonarr_episodes_unavailable:{sid}", protected_count

        files_by_id = {int(f["id"]): f for f in ep_files if isinstance(f, dict) and f.get("id") is not None}
        seasons: dict[int, list[dict[str, Any]]] = {}
        for ep in episodes:
            if not isinstance(ep, dict):
                continue
            snum = ep.get("seasonNumber")
            if snum is None:
                continue
            try:
                s_int = int(snum)
            except (TypeError, ValueError):
                continue
            if s_int < 1 or not ep.get("hasFile") or ep.get("episodeFileId") is None:
                continue
            seasons.setdefault(s_int, []).append(ep)

        # Never delete/empty an entire series or single-season series
        if len(seasons) <= 1:
            protected_count += 1
            continue
        max_season = max(seasons)

        for s_int, eps in sorted(seasons.items()):
            if keep_latest_season and s_int >= max_season:
                protected_count += 1
                continue
            season_ok = True
            file_entries: list[dict[str, Any]] = []
            seen_file_ids: set[int] = set()
            latest_dt: Optional[datetime.datetime] = None

            for ep in eps:
                if identity_keys(ep) & active_keys or identity_keys(ep) & fav_keys:
                    season_ok = False
                    break
                if bool(ep.get("isFavorite", False)):
                    season_ok = False
                    break
                fid = int(ep["episodeFileId"])
                if fid in seen_file_ids:
                    continue
                seen_file_ids.add(fid)
                ef = files_by_id.get(fid)
                if not ef or not ef.get("path"):
                    season_ok = False
                    break
                fpath = Path(str(ef["path"]))
                if fpath.is_symlink() or not _within(fpath, media_res) or not fpath.is_file():
                    season_ok = False
                    break
                try:
                    st = os.stat(fpath.resolve())
                except OSError:
                    season_ok = False
                    break
                if st.st_dev != media_dev or st.st_size <= 0:
                    season_ok = False
                    break
                # Strictly require initial import timestamp (dateAdded); fail closed if absent
                # so newly imported older aired episodes cannot bypass min_age_sec.
                raw_added = str(ef.get("dateAdded") or "")
                added_dt = parse_iso_date(raw_added) if raw_added else FAR_FUTURE
                if added_dt == FAR_FUTURE:
                    season_ok = False
                    break
                if latest_dt is None or added_dt > latest_dt:
                    latest_dt = added_dt
                file_entries.append(
                    {
                        "episode_file_id": fid,
                        "episode_ids": sorted(
                            int(x["id"]) for x in eps if isinstance(x, dict) and x.get("episodeFileId") == fid and x.get("id") is not None
                        ),
                        "path": str(fpath.resolve()),
                        "size_bytes": int(st.st_size),
                    }
                )

            if not season_ok or not file_entries or latest_dt is None:
                protected_count += 1
                continue
            if min_age_sec > 0 and (now_dt - latest_dt).total_seconds() < min_age_sec:
                protected_count += 1
                continue

            candidates.append(
                {
                    "server_url": server_url,
                    "series_id": sid,
                    "series_title": stitle,
                    "season_number": s_int,
                    "stage": stage,
                    "latest_import_at": latest_dt.isoformat(),
                    "quarantine_dir": str(quarantine_res),
                    "total_bytes": sum(f["size_bytes"] for f in file_entries),
                    "used_pct_at_plan": round((used_bytes / float(total_bytes)) * 100.0, 2),
                    "files": sorted(file_entries, key=lambda x: x["episode_file_id"]),
                    "action": "quarantine_move",
                }
            )

    candidates.sort(key=lambda c: (c["latest_import_at"], c["series_id"], c["season_number"]))
    return candidates, "", protected_count


def run_season_quarantine_task(
    *,
    sonarr: Any,
    jellyfin: Any,
    guard: Any,
    settings: SyncSettings,
    quarantine_dir: str,
    total_bytes: Optional[int],
    used_bytes: Optional[int],
    current_stage: int,
    active_terms: Optional[set[str]],
    confirm_hash: str = "",
    apply_actions: bool = False,
    max_seasons: int = 1,
    keep_latest_season: bool = True,
    journal: Optional[list[dict[str, Any]]] = None,
    persist_journal_fn: Optional[Callable[[list[dict[str, Any]]], bool]] = None,
    plan_seen: Optional[dict[str, float]] = None,
    plan_max_age_sec: float = 3600.0,
    now_dt: Optional[datetime.datetime] = None,
    now_epoch: float = 0.0,
) -> dict[str, Any]:
    """Preview or execute reversible same-device season quarantine with full fail-closed checks."""
    res: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "blocked": False,
        "partial_failure": False,
        "mode": "quarantine_reversible",
        "plan_sha256": "",
        "manifest_path": "",
        "protected_count": 0,
        "proposals": [],
        "quarantined_files": [],
        "errors": [],
    }
    if not getattr(sonarr, "configured", False) or not getattr(jellyfin, "configured", False):
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "sonarr_or_jellyfin_not_configured"})
        return res
    if active_terms is None or not isinstance(active_terms, set):
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "active_queue_unavailable"})
        return res
    if total_bytes is None or used_bytes is None or total_bytes <= 0 or used_bytes < 0:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "disk_usage_unavailable"})
        return res

    m_ok, _m_errs = guard.verify_integrity()
    if not m_ok:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "mount_guard_failed"})
        return res

    media_res, quar_res, media_dev, d_err = _validate_dirs(settings.media_dir, quarantine_dir)
    if media_res is None or quar_res is None or media_dev is None:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": d_err})
        return res

    used_pct = min(100.0, (used_bytes / float(total_bytes)) * 100.0)
    stage, _target = compute_storage_stage(used_pct, current_stage, settings)
    if stage <= 0:
        return res

    cur_now = now_dt or datetime.datetime.now(UTC)
    ts = now_epoch if now_epoch > 0 else time.time()

    cands, err, prot_cnt = _plan_candidates(
        sonarr=sonarr,
        jellyfin=jellyfin,
        settings=settings,
        media_res=media_res,
        quarantine_res=quar_res,
        media_dev=media_dev,
        stage=stage,
        total_bytes=total_bytes,
        used_bytes=used_bytes,
        active_terms=active_terms,
        now_dt=cur_now,
        keep_latest_season=keep_latest_season,
    )
    res["protected_count"] = prot_cnt
    if cands is None:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": err})
        return res

    selected = cands[: max(1, int(max_seasons))]
    res["proposals"] = selected
    if not selected:
        return res

    plan_hash = _sha256_canonical({"kind": "season_quarantine_plan_v1", "entries": selected})
    res["plan_sha256"] = plan_hash
    if plan_seen is not None and ts > 0:
        plan_seen.setdefault(plan_hash, ts)
        if len(plan_seen) > 50:
            for k, _ in sorted(plan_seen.items(), key=lambda kv: kv[1])[:-50]:
                plan_seen.pop(k, None)

    if not apply_actions:
        return res

    if (confirm_hash or "").strip().lower() != plan_hash.lower():
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "confirm_hash_mismatch"})
        return res
    if plan_seen is not None and ts > 0 and plan_max_age_sec > 0:
        if (ts - float(plan_seen.get(plan_hash, ts))) > plan_max_age_sec:
            res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "plan_expired"})
            return res

    # Re-verify ALL protection rules right before moving files
    recheck_ok, _ = guard.verify_integrity()
    if not recheck_ok:
        res.update({"ok": False, "blocked": True, "reason": "premove_mount_guard_failed"})
        return res
    re_cands, re_err, _ = _plan_candidates(
        sonarr=sonarr,
        jellyfin=jellyfin,
        settings=settings,
        media_res=media_res,
        quarantine_res=quar_res,
        media_dev=media_dev,
        stage=stage,
        total_bytes=total_bytes,
        used_bytes=used_bytes,
        active_terms=active_terms,
        now_dt=cur_now,
        keep_latest_season=keep_latest_season,
    )
    if re_cands is None:
        res.update({"ok": False, "blocked": True, "reason": f"premove_recheck_failed:{re_err}"})
        return res
    re_hash = _sha256_canonical({"kind": "season_quarantine_plan_v1", "entries": re_cands[: max(1, int(max_seasons))]})
    if re_hash != plan_hash:
        res.update({"ok": False, "blocked": True, "reason": "state_drifted_before_move"})
        return res

    plan_dir = quar_res / f"plan-{plan_hash[:12]}"
    manifest_path = plan_dir / "manifest.json"
    res["manifest_path"] = str(manifest_path)

    manifest_files: list[dict[str, Any]] = []
    for entry in selected:
        for fe in entry["files"]:
            src = Path(fe["path"])
            rel_name = f"s{entry['series_id']}_S{entry['season_number']:02d}_f{fe['episode_file_id']}_{src.name}"
            dst = plan_dir / rel_name
            manifest_files.append(
                {
                    "series_id": entry["series_id"],
                    "season_number": entry["season_number"],
                    "episode_file_id": fe["episode_file_id"],
                    "src": str(src),
                    "dst": str(dst),
                    "size_bytes": fe["size_bytes"],
                    "status": "planned",
                }
            )
    manifest: dict[str, Any] = {
        "kind": "season_quarantine_manifest_v1",
        "plan_sha256": plan_hash,
        "created_at": ts,
        "media_dir": str(media_res),
        "quarantine_dir": str(quar_res),
        "files": manifest_files,
    }
    manifest["purge_plan_sha256"] = _sha256_canonical(
        {"kind": "season_quarantine_purge_v1", "manifest_files": [(f["dst"], f["size_bytes"]) for f in manifest_files]}
    )

    if not _write_json_atomic(manifest_path, manifest):
        res.update({"ok": False, "blocked": True, "reason": "manifest_persist_failed"})
        return res

    j_entry = {
        "timestamp": ts,
        "plan_sha256": plan_hash,
        "manifest_path": str(manifest_path),
        "status": "in_progress",
    }
    if journal is not None:
        journal.append(j_entry)
        if len(journal) > MAX_JOURNAL_ENTRIES:
            del journal[:-MAX_JOURNAL_ENTRIES]
    if persist_journal_fn is not None:
        try:
            saved_ok = bool(persist_journal_fn(journal if journal is not None else [j_entry]))
        except Exception:
            saved_ok = False
        if not saved_ok:
            res.update({"ok": False, "blocked": True, "reason": "journal_persist_failed"})
            return res

    for mf in manifest_files:
        src = Path(mf["src"])
        dst = Path(mf["dst"])
        if dst.exists() and not src.exists():
            if dst.is_symlink() or not dst.is_file() or not _within(dst, quar_res):
                mf["status"] = "skipped_unsafe"
                res["errors"].append(f"resume_unsafe_dst:{mf['episode_file_id']}")
                res["ok"] = False
                continue
            try:
                if os.stat(dst.resolve()).st_size != mf["size_bytes"]:
                    mf["status"] = "resume_size_mismatch"
                    res["errors"].append(f"resume_size_mismatch:{mf['episode_file_id']}")
                    res["ok"] = False
                    continue
            except OSError:
                mf["status"] = "failed"
                res["errors"].append(f"resume_stat_failed:{mf['episode_file_id']}")
                res["ok"] = False
                continue
            mf["status"] = "quarantined"  # idempotent resume
            continue
        if src.is_symlink() or not src.is_file() or not _within(src, media_res):
            mf["status"] = "skipped_unsafe"
            res["errors"].append(f"unsafe_src:{mf['episode_file_id']}")
            res["ok"] = False
            continue
        if dst.exists() or dst.is_symlink():
            mf["status"] = "dst_exists_conflict"
            res["errors"].append(f"dst_exists_conflict:{mf['episode_file_id']}")
            res["ok"] = False
            continue
        try:
            st = os.stat(src.resolve())
            if st.st_dev != media_dev or st.st_size != mf["size_bytes"]:
                mf["status"] = "drifted"
                res["errors"].append(f"file_drifted:{mf['episode_file_id']}")
                res["ok"] = False
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
            mf["status"] = "quarantined"
            res["quarantined_files"].append({"src": mf["src"], "dst": mf["dst"], "size_bytes": mf["size_bytes"]})
        except OSError as exc:
            mf["status"] = "failed"
            res["errors"].append(f"move_failed:{mf['episode_file_id']}:{type(exc).__name__}")
            res["ok"] = False
        if not _write_json_atomic(manifest_path, manifest):
            res["errors"].append(f"manifest_update_failed:{mf['episode_file_id']}")
            res["ok"] = False
            break

    j_entry["status"] = "completed" if res["ok"] else ("partial_failure" if res["quarantined_files"] else "failed")
    if persist_journal_fn is not None and journal is not None:
        persist_journal_fn(journal)
    if res["errors"] and res["quarantined_files"]:
        res["partial_failure"] = True

    if res["quarantined_files"]:
        post_m_ok, _ = guard.verify_integrity()
        if post_m_ok:
            if hasattr(sonarr, "post_command"):
                for sid in sorted({e["series_id"] for e in selected}):
                    sonarr.post_command({"name": "RescanSeries", "seriesId": sid})
            if hasattr(jellyfin, "trigger_refresh"):
                jellyfin.trigger_refresh()
        else:
            res["refresh_suppressed_mount_guard"] = True
    return res


def restore_quarantined_season(
    manifest_path: Path,
    *,
    apply_actions: bool = False,
) -> dict[str, Any]:
    """Preview or atomically restore quarantined season files back to their original paths."""
    res: dict[str, Any] = {"ok": True, "dry_run": not apply_actions, "restored": [], "skipped": [], "errors": []}
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return {"ok": False, "dry_run": True, "error": "manifest_missing_or_symlink"}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "dry_run": True, "error": f"manifest_invalid_json:{type(exc).__name__}"}
    if manifest.get("kind") != "season_quarantine_manifest_v1":
        return {"ok": False, "dry_run": True, "error": "manifest_invalid_kind"}

    media_res, quar_res, media_dev, d_err = _validate_dirs(
        str(manifest.get("media_dir") or ""), str(manifest.get("quarantine_dir") or "")
    )
    if media_res is None or quar_res is None or media_dev is None:
        return {"ok": False, "dry_run": True, "error": d_err}
    if not _within(manifest_path, quar_res):
        return {"ok": False, "dry_run": True, "error": "manifest_outside_quarantine_dir"}

    for mf in manifest.get("files") or []:
        src = Path(str(mf.get("src") or ""))
        dst = Path(str(mf.get("dst") or ""))
        if not _within(src, media_res) or not _within(dst, quar_res) or dst.is_symlink() or src.is_symlink():
            res["errors"].append("unsafe_manifest_path")
            res["ok"] = False
            continue
        if not dst.exists() and src.exists() and src.is_file():
            res["skipped"].append(str(src))
            continue
        if not dst.is_file() or src.exists():
            res["errors"].append(f"cannot_restore:{dst.name}")
            res["ok"] = False
            continue
        if not apply_actions:
            res["restored"].append({"from": str(dst), "to": str(src)})
            continue
        try:
            if os.stat(dst.resolve()).st_dev != media_dev:
                res["errors"].append(f"cross_device:{dst.name}")
                res["ok"] = False
                continue
            src.parent.mkdir(parents=True, exist_ok=True)
            os.rename(dst, src)
            mf["status"] = "restored"
            res["restored"].append({"from": str(dst), "to": str(src)})
        except OSError as exc:
            res["errors"].append(f"restore_failed:{type(exc).__name__}")
            res["ok"] = False
    if apply_actions:
        _write_json_atomic(manifest_path, manifest)
    return res


def resume_quarantined_season(
    manifest_path: Path,
    *,
    apply_actions: bool = False,
) -> dict[str, Any]:
    """Preview or resume remaining unmoved files from an existing partial quarantine manifest."""
    res: dict[str, Any] = {"ok": True, "dry_run": not apply_actions, "quarantined": [], "skipped": [], "errors": [], "partial_failure": False}
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return {**res, "ok": False, "dry_run": True, "error": "manifest_missing_or_symlink"}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {**res, "ok": False, "dry_run": True, "error": f"manifest_invalid_json:{type(exc).__name__}"}
    if manifest.get("kind") != "season_quarantine_manifest_v1":
        return {**res, "ok": False, "dry_run": True, "error": "manifest_invalid_kind"}
    media_res, quar_res, media_dev, d_err = _validate_dirs(
        str(manifest.get("media_dir") or ""), str(manifest.get("quarantine_dir") or "")
    )
    if media_res is None or quar_res is None or media_dev is None:
        return {**res, "ok": False, "dry_run": True, "error": d_err}
    if not _within(manifest_path, quar_res):
        return {**res, "ok": False, "dry_run": True, "error": "manifest_outside_quarantine_dir"}

    for mf in manifest.get("files") or []:
        src = Path(str(mf.get("src") or ""))
        dst = Path(str(mf.get("dst") or ""))
        if not _within(src, media_res) or not _within(dst, quar_res) or src.is_symlink() or dst.is_symlink():
            res["errors"].append("unsafe_manifest_path")
            res["ok"] = False
            continue
        if dst.exists() and not src.exists():
            try:
                if dst.is_file() and os.stat(dst.resolve()).st_size == int(mf.get("size_bytes") or -1):
                    mf["status"] = "quarantined"
                    res["skipped"].append(str(dst))
                    continue
            except OSError:
                pass
            res["errors"].append(f"resume_size_mismatch:{dst.name}")
            res["ok"] = False
            continue
        if not src.is_file() or dst.exists():
            res["errors"].append(f"cannot_resume:{src.name}")
            res["ok"] = False
            continue
        try:
            st = os.stat(src.resolve())
        except OSError as exc:
            res["errors"].append(f"stat_failed:{type(exc).__name__}")
            res["ok"] = False
            continue
        if st.st_dev != media_dev or st.st_size != int(mf.get("size_bytes") or -1):
            res["errors"].append(f"file_drifted:{src.name}")
            res["ok"] = False
            continue
        if not apply_actions:
            res["quarantined"].append({"from": str(src), "to": str(dst)})
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
            mf["status"] = "quarantined"
            res["quarantined"].append({"from": str(src), "to": str(dst)})
        except OSError as exc:
            res["errors"].append(f"move_failed:{type(exc).__name__}")
            res["ok"] = False
        if not _write_json_atomic(manifest_path, manifest):
            res["errors"].append("manifest_update_failed")
            res["ok"] = False
            break
    if res["errors"] and res["quarantined"]:
        res["partial_failure"] = True
    return res


def purge_quarantined_season(
    manifest_path: Path,
    *,
    purge_enabled: bool = False,
    confirm_hash: str = "",
    apply_actions: bool = False,
) -> dict[str, Any]:
    """Irreversibly unlink individual manifest-listed quarantined files (separate opt-in + hash)."""
    res: dict[str, Any] = {"ok": True, "dry_run": not (apply_actions and purge_enabled), "purged": [], "errors": [], "blocked": False}
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return {**res, "ok": False, "blocked": True, "reason": "manifest_missing_or_symlink"}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {**res, "ok": False, "blocked": True, "reason": f"manifest_invalid_json:{type(exc).__name__}"}
    if manifest.get("kind") != "season_quarantine_manifest_v1":
        return {**res, "ok": False, "blocked": True, "reason": "manifest_invalid_kind"}

    expected_hash = str(manifest.get("purge_plan_sha256") or "")
    res["purge_plan_sha256"] = expected_hash
    if apply_actions and not purge_enabled:
        return {**res, "ok": False, "blocked": True, "dry_run": True, "reason": "purge_opt_in_disabled"}
    if not apply_actions or not purge_enabled:
        return res
    if not expected_hash or (confirm_hash or "").strip().lower() != expected_hash.lower():
        return {**res, "ok": False, "blocked": True, "dry_run": True, "reason": "purge_confirm_hash_mismatch"}

    raw_quar = str(manifest.get("quarantine_dir") or "").strip()
    if not raw_quar:
        return {**res, "ok": False, "blocked": True, "dry_run": True, "reason": "quarantine_dir_missing"}
    q_path = Path(raw_quar)
    if q_path.is_symlink() or not q_path.is_dir():
        return {**res, "ok": False, "blocked": True, "dry_run": True, "reason": "quarantine_dir_missing_or_symlink"}
    quar_res = q_path.resolve()
    if not _within(manifest_path, quar_res):
        return {**res, "ok": False, "blocked": True, "dry_run": True, "reason": "manifest_outside_quarantine_dir"}
    try:
        quar_dev = os.stat(quar_res).st_dev
    except OSError:
        return {**res, "ok": False, "blocked": True, "dry_run": True, "reason": "quarantine_dir_stat_failed"}
    for mf in manifest.get("files") or []:
        dst = Path(str(mf.get("dst") or ""))
        if dst.is_symlink() or not _within(dst, quar_res):
            res["errors"].append("unsafe_purge_path")
            res["ok"] = False
            continue
        if not dst.exists():
            continue
        if not dst.is_file():
            res["errors"].append("not_regular_file")
            res["ok"] = False
            continue
        try:
            st = os.stat(dst.resolve())
            if st.st_dev != quar_dev or st.st_size != int(mf.get("size_bytes") or -1):
                res["errors"].append("purge_size_or_device_mismatch")
                res["ok"] = False
                continue
            dst.unlink()
            mf["status"] = "purged"
            res["purged"].append(str(dst))
        except OSError as exc:
            res["errors"].append(f"unlink_failed:{type(exc).__name__}")
            res["ok"] = False
    _write_json_atomic(manifest_path, manifest)
    return res
