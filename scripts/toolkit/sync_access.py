"""Explicit, fail-closed Jellyfin user access synchronization (default OFF).

Design & safety guarantees:
  - Disabled by default (`MEDIA_SYNC_ENABLE_ACCESS_SYNC=false`).
  - Requires an explicit local JSON mapping file (`MEDIA_SYNC_ACCESS_MAP_FILE`).
  - Never grants global access (`EnableAllFolders=true` or `IsAdministrator=true`)
    unless the specific user entry explicitly sets `"allow_global_grant": true`.
  - Rejects wildcard/empty/duplicate usernames and unknown library folder names.
  - Never touches unmapped users or usernames listed in `MEDIA_SYNC_SERVICE_USERS`.
  - Enforces a bounded change cap (`max_changes_per_cycle`, default 5).
  - Mutating apply requires ALL FOUR gates:
      1. `MEDIA_SYNC_ENABLE_ACCESS_SYNC=true`
      2. `MEDIA_SYNC_DRY_RUN=false`
      3. `--apply`
      4. `MEDIA_SYNC_ACCESS_CONFIRM_HASH` matching the canonical mapping SHA-256.
  - Captures `previous_policy` rollback snapshots before any mutation.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Optional

from .http_client import sanitize_text

MAX_ACCESS_SNAPSHOTS = 20
_FORBIDDEN_NAMES = frozenset({"", "*", "all", "any", "everyone", "admin*"})


def canonical_map_sha256(access_map: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest of the parsed explicit access map."""
    raw = json.dumps(access_map, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load_access_map(path: str) -> tuple[Optional[dict[str, Any]], str, str]:
    """Read and validate an explicit access map JSON file.

    Returns (parsed_map_or_none, map_sha256, error_reason).
    """
    raw_path = (path or "").strip()
    if not raw_path:
        return None, "", "access_map_file_not_set"
    p = Path(raw_path)
    if p.is_symlink() or not p.is_file():
        return None, "", "access_map_file_missing_or_symlink"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, "", f"access_map_invalid_json:{type(exc).__name__}"
    ok, err = validate_access_map(data)
    if not ok:
        return None, "", err
    return data, canonical_map_sha256(data), ""


def validate_access_map(data: Any) -> tuple[bool, str]:
    """Validate explicit user mapping schema and reject wildcard/global-grant misuse."""
    if not isinstance(data, dict) or not isinstance(data.get("users"), list):
        return False, "access_map_schema_requires_users_list"
    seen: set[str] = set()
    for idx, entry in enumerate(data["users"]):
        if not isinstance(entry, dict):
            return False, f"entry_{idx}_not_object"
        uname = str(entry.get("jellyfin_user") or "").strip().lower()
        if uname in _FORBIDDEN_NAMES or "*" in uname:
            return False, f"entry_{idx}_forbidden_username"
        if uname in seen:
            return False, f"duplicate_username:{sanitize_text(uname)}"
        seen.add(uname)

        folders = entry.get("allow_folders")
        if folders is not None:
            if not isinstance(folders, list) or not all(isinstance(f, str) and f.strip() for f in folders):
                return False, f"entry_{idx}_invalid_allow_folders"
            if any(f.strip() == "*" for f in folders):
                return False, f"entry_{idx}_wildcard_folder_rejected"

        allow_global = bool(entry.get("allow_global_grant", False))
        if bool(entry.get("enable_all_folders", False)) and not allow_global:
            return False, f"entry_{idx}_global_all_folders_rejected"
        if bool(entry.get("is_administrator", False)) and not allow_global:
            return False, f"entry_{idx}_global_admin_rejected"

        mpr = entry.get("max_parental_rating")
        if mpr is not None and (not isinstance(mpr, int) or isinstance(mpr, bool) or mpr < 0 or mpr > 100):
            return False, f"entry_{idx}_invalid_max_parental_rating"
    return True, ""


def _resolve_folder_ids(media_folders: list[dict[str, Any]]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for folder in media_folders:
        if not isinstance(folder, dict):
            continue
        name = str(folder.get("Name") or "").strip().lower()
        fid = str(folder.get("Id") or "").strip()
        if name and fid:
            mapping[name] = fid
    return mapping


def _compute_target_policy(
    current_policy: dict[str, Any],
    entry: dict[str, Any],
    folder_ids: dict[str, str],
) -> tuple[Optional[dict[str, Any]], dict[str, Any], str]:
    """Compute desired policy overlay + field diff without mutating current_policy."""
    desired: dict[str, Any] = dict(current_policy)
    diff: dict[str, Any] = {}

    def _set_field(key: str, new_val: Any) -> None:
        if desired.get(key) != new_val:
            diff[key] = {"from": desired.get(key), "to": new_val}
            desired[key] = new_val

    if "enable_all_folders" in entry:
        _set_field("EnableAllFolders", bool(entry["enable_all_folders"]))

    if "allow_folders" in entry and entry["allow_folders"] is not None:
        resolved_ids: list[str] = []
        for raw_name in entry["allow_folders"]:
            fid = folder_ids.get(raw_name.strip().lower())
            if not fid:
                return None, {}, f"unknown_folder:{sanitize_text(raw_name)}"
            if fid not in resolved_ids:
                resolved_ids.append(fid)
        target_sorted = sorted(resolved_ids)
        cur_sorted = sorted(str(x) for x in (desired.get("EnabledFolders") or []))
        if cur_sorted != target_sorted:
            diff["EnabledFolders"] = {"from": cur_sorted, "to": target_sorted}
            desired["EnabledFolders"] = target_sorted
        if not bool(entry.get("enable_all_folders", False)):
            _set_field("EnableAllFolders", False)

    if "is_administrator" in entry:
        _set_field("IsAdministrator", bool(entry["is_administrator"]))
    if "allow_downloads" in entry:
        _set_field("EnableContentDownloading", bool(entry["allow_downloads"]))
    if "allow_remote_access" in entry:
        _set_field("EnableRemoteAccess", bool(entry["allow_remote_access"]))
    if "max_parental_rating" in entry:
        _set_field("MaxParentalRating", entry["max_parental_rating"])

    return desired, diff, ""


def run_access_sync_task(
    *,
    jellyfin: Any,
    access_map_file: str,
    confirm_hash: str,
    excluded_usernames: frozenset[str],
    max_changes: int,
    apply_actions: bool,
    snapshots: Optional[list[dict[str, Any]]] = None,
    now: float = 0.0,
) -> dict[str, Any]:
    """Audit/preview or apply explicit Jellyfin user policy sync with fail-closed gates."""
    result: dict[str, Any] = {
        "enabled": True,
        "dry_run": not apply_actions,
        "blocked": False,
        "map_sha256": "",
        "proposals": [],
        "applied": [],
        "unchanged": [],
        "unmapped_users": [],
        "skipped_service_users": [],
        "errors": [],
    }
    access_map, map_hash, err = load_access_map(access_map_file)
    if access_map is None:
        result["blocked"] = True
        result["reason"] = err
        return result
    result["map_sha256"] = map_hash

    if not getattr(jellyfin, "configured", False):
        result["blocked"] = True
        result["reason"] = "jellyfin_not_configured"
        return result

    users = jellyfin.users()
    folders = jellyfin.media_folders()
    if not isinstance(users, list) or not isinstance(folders, list):
        result["blocked"] = True
        result["reason"] = "jellyfin_users_or_folders_unavailable"
        return result

    folder_ids = _resolve_folder_ids(folders)
    excluded_l = {u.strip().lower() for u in excluded_usernames}
    entries_by_name = {
        str(e["jellyfin_user"]).strip().lower(): e
        for e in access_map["users"]
    }

    pending_updates: list[tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for user in users:
        if not isinstance(user, dict):
            continue
        uname = str(user.get("Name") or "").strip()
        uname_l = uname.lower()
        uid = str(user.get("Id") or "").strip()
        if not uid or not uname:
            continue
        if uname_l in excluded_l:
            result["skipped_service_users"].append(uname)
            continue
        entry = entries_by_name.get(uname_l)
        if entry is None:
            result["unmapped_users"].append(uname)
            continue
        cur_policy = user.get("Policy")
        if not isinstance(cur_policy, dict):
            result["blocked"] = True
            result["reason"] = f"missing_policy_for:{sanitize_text(uname)}"
            return result
        desired_policy, diff, perr = _compute_target_policy(cur_policy, entry, folder_ids)
        if desired_policy is None:
            result["blocked"] = True
            result["reason"] = f"{sanitize_text(uname)}:{perr}"
            return result
        if not diff:
            result["unchanged"].append(uname)
            continue
        pending_updates.append((uid, uname, cur_policy, desired_policy, diff))
        result["proposals"].append({"user": uname, "user_id": uid, "changes": diff})

    # Warn if mapping references unknown Jellyfin users (do not silently ignore)
    live_names = {str(u.get("Name") or "").strip().lower() for u in users if isinstance(u, dict)}
    missing_users = sorted(name for name in entries_by_name if name not in live_names)
    if missing_users:
        result["missing_users"] = missing_users

    if len(pending_updates) > max(1, int(max_changes)):
        result["blocked"] = True
        result["reason"] = f"max_changes_exceeded:{len(pending_updates)}>{max_changes}"
        return result

    if not apply_actions or not pending_updates:
        return result

    clean_confirm = (confirm_hash or "").strip().lower()
    if clean_confirm != map_hash.lower():
        result["blocked"] = True
        result["reason"] = "confirm_hash_mismatch"
        result["dry_run"] = True
        return result

    for uid, uname, prev_policy, desired_policy, diff in pending_updates:
        if snapshots is not None:
            snapshots.append(
                {
                    "timestamp": now,
                    "user_id": uid,
                    "user": uname,
                    "previous_policy": dict(prev_policy),
                }
            )
            if len(snapshots) > MAX_ACCESS_SNAPSHOTS:
                del snapshots[:-MAX_ACCESS_SNAPSHOTS]
        ok = jellyfin.update_user_policy(uid, desired_policy)
        if ok:
            result["applied"].append({"user": uname, "user_id": uid, "changes": diff})
        else:
            result["errors"].append(f"policy_update_failed:{sanitize_text(uname)}")
    return result
