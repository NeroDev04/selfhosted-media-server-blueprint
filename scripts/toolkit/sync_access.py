"""Explicit, fail-closed Jellyfin user access synchronization (default OFF).

Design & safety guarantees:
  - Disabled by default (`MEDIA_SYNC_ENABLE_ACCESS_SYNC=false`).
  - Requires an explicit local JSON mapping file (`MEDIA_SYNC_ACCESS_MAP_FILE`).
  - Rejects wildcard/empty/duplicate usernames, duplicate server users/folders,
    unknown library folder names, malformed policies, and unapproved global grants
    (`EnableAllFolders=true` or `IsAdministrator=true`).
  - Refuses to modify existing administrator accounts unless the map entry explicitly
    sets `"allow_global_grant": true`.
  - Never touches unmapped users or usernames listed in `MEDIA_SYNC_SERVICE_USERS`.
  - Binds `plan_sha256` to the concrete live change plan: `server_id`, `map_sha256`,
    target `user_id`/`username`, previous policy digest, resolved folder IDs, and
    exact diff / desired policy digest. Any drift invalidates confirmation.
  - Supports plan expiry (`plan_max_age_sec`, default 3600s) when `plan_seen` is tracked.
  - Persists `previous_policy` rollback snapshot atomically BEFORE each write via
    `persist_snapshot_fn`; aborts fail-closed if persistence fails.
  - Re-fetches the user policy immediately before each write to block concurrent drift.
  - Mutating apply requires ALL FOUR gates:
      1. `MEDIA_SYNC_ENABLE_ACCESS_SYNC=true`
      2. `MEDIA_SYNC_DRY_RUN=false`
      3. `--apply`
      4. `MEDIA_SYNC_ACCESS_CONFIRM_HASH` matching the concrete `plan_sha256`.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Optional

from .http_client import sanitize_text

MAX_ACCESS_SNAPSHOTS = 20
_FORBIDDEN_NAMES = frozenset({"", "*", "all", "any", "everyone", "admin*"})


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def canonical_map_sha256(access_map: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest of the parsed explicit access map."""
    return _sha256_canonical(access_map)


def build_access_rollback_plan(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Return a non-mutating rollback preview describing how to restore a saved policy."""
    uid = str(snapshot.get("user_id") or "")
    prev = snapshot.get("previous_policy")
    if not uid or not isinstance(prev, dict):
        return {"ok": False, "error": "invalid_snapshot"}
    return {
        "ok": True,
        "dry_run": True,
        "user": sanitize_text(snapshot.get("user") or ""),
        "user_id": uid,
        "method": "POST",
        "endpoint": f"/Users/{uid}/Policy",
        "policy_sha256": _sha256_canonical(prev),
        "previous_policy": dict(prev),
    }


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


def _resolve_folder_ids(media_folders: list[dict[str, Any]]) -> tuple[Optional[dict[str, str]], str]:
    mapping: dict[str, str] = {}
    seen_ids: set[str] = set()
    for folder in media_folders:
        if not isinstance(folder, dict):
            return None, "malformed_media_folder_entry"
        name = str(folder.get("Name") or "").strip().lower()
        fid = str(folder.get("Id") or "").strip()
        if not name or not fid:
            return None, "malformed_media_folder_entry"
        if name in mapping:
            return None, f"ambiguous_folder_name:{sanitize_text(name)}"
        if fid in seen_ids:
            return None, f"duplicate_folder_id:{sanitize_text(fid)}"
        mapping[name] = fid
        seen_ids.add(fid)
    return mapping, ""


def _compute_target_policy(
    current_policy: dict[str, Any],
    entry: dict[str, Any],
    folder_ids: dict[str, str],
) -> tuple[Optional[dict[str, Any]], dict[str, Any], str]:
    """Compute desired policy overlay + field diff without mutating current_policy."""
    desired: dict[str, Any] = dict(current_policy)
    diff: dict[str, Any] = {}

    if "EnabledFolders" in current_policy and current_policy["EnabledFolders"] is not None:
        if not isinstance(current_policy["EnabledFolders"], list):
            return None, {}, "malformed_enabled_folders"

    if bool(current_policy.get("IsAdministrator", False)) and not bool(entry.get("allow_global_grant", False)):
        return None, {}, "cannot_modify_admin_account_without_allow_global_grant"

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


def _build_plan_digest(
    *,
    server_id: str,
    map_hash: str,
    pending_updates: list[tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any]]],
) -> str:
    """Hash concrete server identity, map digest, user IDs, previous & desired policies."""
    entries = []
    for uid, uname, prev_pol, desired_pol, diff in sorted(pending_updates, key=lambda x: x[0]):
        entries.append(
            {
                "user_id": uid,
                "username": uname.lower(),
                "previous_policy_sha256": _sha256_canonical(prev_pol),
                "desired_policy_sha256": _sha256_canonical(desired_pol),
                "changes": diff,
            }
        )
    return _sha256_canonical(
        {
            "kind": "jellyfin_access_sync_plan_v1",
            "server_id": server_id,
            "map_sha256": map_hash,
            "entries": entries,
        }
    )


def _refetch_user(jellyfin: Any, uid: str) -> Optional[dict[str, Any]]:
    if hasattr(jellyfin, "user"):
        u = jellyfin.user(uid)
        if isinstance(u, dict):
            return u
        return None
    users = jellyfin.users()
    if not isinstance(users, list):
        return None
    matches = [u for u in users if isinstance(u, dict) and str(u.get("Id") or "").strip() == uid]
    return matches[0] if len(matches) == 1 else None


def run_access_sync_task(
    *,
    jellyfin: Any,
    access_map_file: str,
    confirm_hash: str,
    excluded_usernames: frozenset[str],
    max_changes: int,
    apply_actions: bool,
    snapshots: Optional[list[dict[str, Any]]] = None,
    persist_snapshot_fn: Optional[Callable[[list[dict[str, Any]]], bool]] = None,
    plan_seen: Optional[dict[str, float]] = None,
    plan_max_age_sec: float = 3600.0,
    now: float = 0.0,
) -> dict[str, Any]:
    """Audit/preview or apply explicit Jellyfin user policy sync with concrete plan binding."""
    result: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "blocked": False,
        "partial_failure": False,
        "server_id": "",
        "map_sha256": "",
        "plan_sha256": "",
        "proposals": [],
        "applied": [],
        "unchanged": [],
        "unmapped_users": [],
        "skipped_service_users": [],
        "errors": [],
    }
    access_map, map_hash, err = load_access_map(access_map_file)
    if access_map is None:
        result.update({"ok": False, "blocked": True, "reason": err})
        return result
    result["map_sha256"] = map_hash

    if not getattr(jellyfin, "configured", False):
        result.update({"ok": False, "blocked": True, "reason": "jellyfin_not_configured"})
        return result

    sys_info = jellyfin.system_info() if hasattr(jellyfin, "system_info") else None
    server_id = str(sys_info.get("Id") or "").strip() if isinstance(sys_info, dict) else ""
    if not server_id:
        result.update({"ok": False, "blocked": True, "reason": "jellyfin_server_id_unavailable"})
        return result
    result["server_id"] = server_id

    users = jellyfin.users()
    folders = jellyfin.media_folders()
    if not isinstance(users, list) or not isinstance(folders, list):
        result.update({"ok": False, "blocked": True, "reason": "jellyfin_users_or_folders_unavailable"})
        return result

    folder_ids, f_err = _resolve_folder_ids(folders)
    if folder_ids is None:
        result.update({"ok": False, "blocked": True, "reason": f_err})
        return result

    # Reject ambiguous duplicate usernames or duplicate user IDs returned by server
    seen_server_names: set[str] = set()
    seen_server_ids: set[str] = set()
    for user in users:
        if not isinstance(user, dict):
            result.update({"ok": False, "blocked": True, "reason": "malformed_jellyfin_user_entry"})
            return result
        uname = str(user.get("Name") or "").strip()
        uid = str(user.get("Id") or "").strip()
        if not uname or not uid:
            result.update({"ok": False, "blocked": True, "reason": "malformed_jellyfin_user_entry"})
            return result
        if uname.lower() in seen_server_names:
            result.update({"ok": False, "blocked": True, "reason": f"ambiguous_server_username:{sanitize_text(uname)}"})
            return result
        if uid in seen_server_ids:
            result.update({"ok": False, "blocked": True, "reason": f"duplicate_server_user_id:{sanitize_text(uid)}"})
            return result
        seen_server_names.add(uname.lower())
        seen_server_ids.add(uid)

    excluded_l = {u.strip().lower() for u in excluded_usernames}
    entries_by_name = {
        str(e["jellyfin_user"]).strip().lower(): e
        for e in access_map["users"]
    }

    pending_updates: list[tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for user in users:
        uname = str(user["Name"]).strip()
        uname_l = uname.lower()
        uid = str(user["Id"]).strip()
        if uname_l in excluded_l:
            result["skipped_service_users"].append(uname)
            continue
        entry = entries_by_name.get(uname_l)
        if entry is None:
            result["unmapped_users"].append(uname)
            continue
        cur_policy = user.get("Policy")
        if not isinstance(cur_policy, dict):
            result.update({"ok": False, "blocked": True, "reason": f"missing_policy_for:{sanitize_text(uname)}"})
            return result
        desired_policy, diff, perr = _compute_target_policy(cur_policy, entry, folder_ids)
        if desired_policy is None:
            result.update({"ok": False, "blocked": True, "reason": f"{sanitize_text(uname)}:{perr}"})
            return result
        if not diff:
            result["unchanged"].append(uname)
            continue
        pending_updates.append((uid, uname, cur_policy, desired_policy, diff))
        result["proposals"].append(
            {
                "user": uname,
                "user_id": uid,
                "previous_policy_sha256": _sha256_canonical(cur_policy),
                "desired_policy_sha256": _sha256_canonical(desired_policy),
                "changes": diff,
            }
        )

    missing_users = sorted(name for name in entries_by_name if name not in seen_server_names)
    if missing_users:
        result["missing_users"] = missing_users

    if pending_updates:
        result["plan_sha256"] = _build_plan_digest(
            server_id=server_id,
            map_hash=map_hash,
            pending_updates=pending_updates,
        )
        if plan_seen is not None and now > 0:
            plan_seen.setdefault(result["plan_sha256"], now)
            if len(plan_seen) > 50:
                oldest = sorted(plan_seen.items(), key=lambda kv: kv[1])[:-50]
                for k, _ in oldest:
                    plan_seen.pop(k, None)

    if len(pending_updates) > max(1, int(max_changes)):
        result.update(
            {
                "ok": False,
                "blocked": True,
                "dry_run": True,
                "reason": f"max_changes_exceeded:{len(pending_updates)}>{max_changes}",
            }
        )
        return result

    if not apply_actions or not pending_updates:
        return result

    clean_confirm = (confirm_hash or "").strip().lower()
    if not result["plan_sha256"] or clean_confirm != result["plan_sha256"].lower():
        result.update({"ok": False, "blocked": True, "dry_run": True, "reason": "confirm_hash_mismatch"})
        return result

    if plan_seen is not None and now > 0 and plan_max_age_sec > 0:
        first_seen = float(plan_seen.get(result["plan_sha256"], now))
        if (now - first_seen) > plan_max_age_sec:
            result.update({"ok": False, "blocked": True, "dry_run": True, "reason": "plan_expired"})
            return result

    for uid, uname, prev_policy, desired_policy, diff in pending_updates:
        # Re-fetch right before mutating to catch concurrent policy/identity drift
        live_user = _refetch_user(jellyfin, uid)
        if not isinstance(live_user, dict):
            result["errors"].append(f"prewrite_user_unavailable:{sanitize_text(uname)}")
            result["partial_failure"] = bool(result["applied"])
            result["ok"] = False
            continue
        live_name = str(live_user.get("Name") or "").strip().lower()
        live_pol = live_user.get("Policy")
        if live_name != uname.lower() or not isinstance(live_pol, dict) or _sha256_canonical(live_pol) != _sha256_canonical(prev_policy):
            result["errors"].append(f"policy_drifted_before_write:{sanitize_text(uname)}")
            result["partial_failure"] = bool(result["applied"])
            result["ok"] = False
            continue

        snap_entry = {
            "timestamp": now,
            "server_id": server_id,
            "user_id": uid,
            "user": uname,
            "previous_policy": dict(prev_policy),
        }
        if snapshots is not None:
            snapshots.append(snap_entry)
            if len(snapshots) > MAX_ACCESS_SNAPSHOTS:
                del snapshots[:-MAX_ACCESS_SNAPSHOTS]
        if persist_snapshot_fn is not None:
            try:
                saved_ok = bool(persist_snapshot_fn(snapshots if snapshots is not None else [snap_entry]))
            except Exception:
                saved_ok = False
            if not saved_ok:
                if snapshots is not None and snapshots and snapshots[-1] is snap_entry:
                    snapshots.pop()
                result["errors"].append(f"snapshot_persist_failed:{sanitize_text(uname)}")
                result["blocked"] = True
                result["partial_failure"] = bool(result["applied"])
                result["ok"] = False
                return result

        ok = jellyfin.update_user_policy(uid, desired_policy)
        if not ok:
            result["errors"].append(f"policy_update_failed:{sanitize_text(uname)}")
            result["partial_failure"] = bool(result["applied"])
            result["ok"] = False
            continue
        rb_user = _refetch_user(jellyfin, uid)
        rb_name = str(rb_user.get("Name") or "").strip().lower() if isinstance(rb_user, dict) else ""
        rb_pol = rb_user.get("Policy") if isinstance(rb_user, dict) else None
        if not isinstance(rb_user, dict) or rb_name != uname.lower() or not isinstance(rb_pol, dict):
            result["errors"].append(f"policy_readback_failed:{sanitize_text(uname)}")
            result["partial_failure"] = bool(result["applied"])
            result["ok"] = False
            continue
        mismatched = False
        for key in diff:
            exp_val = desired_policy.get(key)
            got_val = rb_pol.get(key)
            if key == "EnabledFolders":
                if not isinstance(got_val, list) or sorted(str(x) for x in got_val) != sorted(str(x) for x in (exp_val or [])):
                    mismatched = True
                    break
            elif got_val != exp_val:
                mismatched = True
                break
        if mismatched:
            result["errors"].append(f"policy_readback_mismatch:{sanitize_text(uname)}")
            result["partial_failure"] = bool(result["applied"])
            result["ok"] = False
            continue
        result["applied"].append({"user": uname, "user_id": uid, "changes": diff})

    if result["errors"] and result["applied"]:
        result["partial_failure"] = True
    return result
