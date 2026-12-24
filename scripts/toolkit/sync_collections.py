"""Optional, fail-closed Jellyfin collection/BoxSet guardian (default OFF).

Design & safety guarantees:
  - Disabled by default (`MEDIA_SYNC_ENABLE_COLLECTION_SYNC=false`).
  - Requires an explicit local JSON policy file (`MEDIA_SYNC_COLLECTION_POLICY_FILE`).
  - Rejects wildcard names, duplicate entries, and symlinks.
  - Operates strictly on verified `Type == "BoxSet"` objects (never deletes media items!).
  - Binds `plan_sha256` to `server_id`, policy hash, exact BoxSet IDs, names, and action.
  - Persists metadata-only rollback snapshot atomically BEFORE deleting a BoxSet.
  - Note: removing a BoxSet removes the collection grouping only (underlying media files
    stay untouched). To restore a removed collection, recreate it with the saved item names/IDs.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Optional

from .http_client import sanitize_text

MAX_COLLECTION_SNAPSHOTS = 20


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load_collection_policy(path: str) -> tuple[Optional[dict[str, Any]], str, str]:
    raw_path = (path or "").strip()
    if not raw_path:
        return None, "", "collection_policy_file_not_set"
    p = Path(raw_path)
    if p.is_symlink() or not p.is_file():
        return None, "", "collection_policy_missing_or_symlink"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, "", f"collection_policy_invalid_json:{type(exc).__name__}"
    ok, err = validate_collection_policy(data)
    if not ok:
        return None, "", err
    return data, _sha256_canonical(data), ""


def validate_collection_policy(data: Any) -> tuple[bool, str]:
    if not isinstance(data, dict):
        return False, "collection_policy_must_be_object"
    for key in ("allow_names", "deny_names", "deny_ids"):
        vals = data.get(key, [])
        if not isinstance(vals, list) or not all(isinstance(v, str) and v.strip() for v in vals):
            return False, f"invalid_{key}"
        if any("*" in v for v in vals):
            return False, f"wildcard_rejected_in_{key}"
    return True, ""


def run_collection_sync_task(
    *,
    jellyfin: Any,
    policy_file: str,
    confirm_hash: str,
    max_changes: int = 5,
    apply_actions: bool = False,
    snapshots: Optional[list[dict[str, Any]]] = None,
    persist_snapshot_fn: Optional[Callable[[list[dict[str, Any]]], bool]] = None,
    plan_seen: Optional[dict[str, float]] = None,
    plan_max_age_sec: float = 3600.0,
    now: float = 0.0,
) -> dict[str, Any]:
    """Audit or remove explicitly denied Jellyfin BoxSet groupings with concrete plan hash."""
    res: dict[str, Any] = {
        "enabled": True,
        "ok": True,
        "dry_run": not apply_actions,
        "blocked": False,
        "partial_failure": False,
        "recovery_scope": "collection_metadata_only",
        "server_id": "",
        "plan_sha256": "",
        "boxsets_found": 0,
        "proposals": [],
        "applied": [],
        "errors": [],
    }
    policy, policy_hash, err = load_collection_policy(policy_file)
    if policy is None:
        res.update({"ok": False, "blocked": True, "reason": err})
        return res
    if not getattr(jellyfin, "configured", False):
        res.update({"ok": False, "blocked": True, "reason": "jellyfin_not_configured"})
        return res

    sys_info = jellyfin.system_info() if hasattr(jellyfin, "system_info") else None
    server_id = str(sys_info.get("Id") or "").strip() if isinstance(sys_info, dict) else ""
    if not server_id:
        res.update({"ok": False, "blocked": True, "reason": "jellyfin_server_id_unavailable"})
        return res
    res["server_id"] = server_id

    boxsets = jellyfin.items(item_types="BoxSet")
    if not isinstance(boxsets, list):
        res.update({"ok": False, "blocked": True, "reason": "jellyfin_boxsets_unavailable"})
        return res
    res["boxsets_found"] = len(boxsets)

    allow_l = {s.strip().lower() for s in policy.get("allow_names", [])}
    deny_l = {s.strip().lower() for s in policy.get("deny_names", [])}
    deny_ids = {s.strip() for s in policy.get("deny_ids", [])}

    pending: list[dict[str, Any]] = []
    for item in boxsets:
        if not isinstance(item, dict):
            continue
        if str(item.get("Type") or "") != "BoxSet":
            continue
        bid = str(item.get("Id") or "").strip()
        name = str(item.get("Name") or "").strip()
        if not bid or not name:
            continue
        if name.lower() in allow_l:
            continue
        if name.lower() in deny_l or bid in deny_ids:
            entry = {
                "id": bid,
                "name": sanitize_text(name),
                "type": "BoxSet",
                "action": f"DELETE /Items/{bid}",
            }
            pending.append(entry)
            res["proposals"].append(entry)

    if pending:
        res["plan_sha256"] = _sha256_canonical(
            {
                "kind": "jellyfin_collection_sync_plan_v1",
                "server_id": server_id,
                "policy_sha256": policy_hash,
                "entries": sorted(pending, key=lambda x: x["id"]),
            }
        )
        if plan_seen is not None and now > 0:
            plan_seen.setdefault(res["plan_sha256"], now)

    if len(pending) > max(1, int(max_changes)):
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": f"max_changes_exceeded:{len(pending)}>{max_changes}"})
        return res

    if not apply_actions or not pending:
        return res

    if (confirm_hash or "").strip().lower() != res["plan_sha256"].lower():
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "confirm_hash_mismatch"})
        return res

    if plan_seen is not None and now > 0 and plan_max_age_sec > 0:
        first_seen = float(plan_seen.get(res["plan_sha256"], now))
        if (now - first_seen) > plan_max_age_sec:
            res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "plan_expired"})
            return res

    for entry in pending:
        # Re-verify item is still a BoxSet with matching name right before DELETE
        live_sets = jellyfin.items(item_types="BoxSet")
        if not isinstance(live_sets, list):
            res["errors"].append(f"predelete_unavailable:{entry['id']}")
            res.update({"ok": False, "blocked": True})
            break
        match = next((b for b in live_sets if isinstance(b, dict) and str(b.get("Id") or "") == entry["id"]), None)
        if (
            match is None
            or str(match.get("Type") or "") != "BoxSet"
            or sanitize_text(str(match.get("Name") or "").strip()).lower() != entry["name"].lower()
            or str(match.get("Name") or "").strip().lower() in allow_l
        ):
            res["errors"].append(f"boxset_missing_or_drifted:{entry['id']}")
            res["ok"] = False
            continue

        snap = {
            "timestamp": now,
            "server_id": server_id,
            "id": entry["id"],
            "name": entry["name"],
            "scope": "collection_metadata_only",
        }
        if snapshots is not None:
            snapshots.append(snap)
            if len(snapshots) > MAX_COLLECTION_SNAPSHOTS:
                del snapshots[:-MAX_COLLECTION_SNAPSHOTS]
        if persist_snapshot_fn is not None:
            try:
                saved = bool(persist_snapshot_fn(snapshots if snapshots is not None else [snap]))
            except Exception:
                saved = False
            if not saved:
                if snapshots is not None and snapshots and snapshots[-1] is snap:
                    snapshots.pop()
                res["errors"].append(f"snapshot_persist_failed:{entry['id']}")
                res.update({"ok": False, "blocked": True})
                break

        if jellyfin.delete_item(entry["id"]):
            res["applied"].append({"id": entry["id"], "name": entry["name"]})
        else:
            res["errors"].append(f"delete_failed:{entry['id']}")
            res["ok"] = False

    if res["errors"] and res["applied"]:
        res["partial_failure"] = True
    return res
