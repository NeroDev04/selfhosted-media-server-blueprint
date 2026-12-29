#!/usr/bin/env python3
"""Optional API-driven Jellyfin branding, CSS, dashboard & client settings configurator.

Safety guarantees:
  - Dry-run by default (never mutates Jellyfin unless --apply + matching --confirm-hash).
  - Binds `plan_sha256` to `server_id`, previous state, and desired state.
  - Rejects symlinks, oversized CSS (> 64 KiB), `javascript:` URIs, and external `@import`.
  - Atomically writes a mode-0600 pre-write backup snapshot BEFORE applying changes.
  - Supports `--rollback-preview <snapshot>` (read-only) for safe manual reversion.
  - Never prints API keys, secrets, or tokens.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from toolkit.http_client import HttpClient, sanitize_text  # noqa: E402
from toolkit.sync_clients import JellyfinApiClient  # noqa: E402

MAX_CSS_BYTES = 65536
RE_UNSAFE_CSS = re.compile(
    r"(javascript\s*:|@import\s+(?:url\s*\()?\s*['\"]?https?://|expression\s*\(|data\s*:\s*text/html)",
    re.IGNORECASE,
)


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


def validate_custom_css(css_text: str) -> tuple[bool, str]:
    raw_bytes = css_text.encode("utf-8")
    if len(raw_bytes) > MAX_CSS_BYTES:
        return False, f"css_exceeds_max_bytes:{len(raw_bytes)}>{MAX_CSS_BYTES}"
    if RE_UNSAFE_CSS.search(css_text):
        return False, "css_contains_disallowed_construct"
    return True, ""


def load_profile(profile_path: Path) -> tuple[Optional[dict[str, Any]], str]:
    if profile_path.is_symlink() or not profile_path.is_file():
        return None, "profile_missing_or_symlink"
    try:
        data = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"profile_invalid_json:{type(exc).__name__}"
    if not isinstance(data, dict):
        return None, "profile_must_be_object"

    branding = data.get("branding")
    if branding is not None and not isinstance(branding, dict):
        return None, "branding_must_be_object"
    if isinstance(branding, dict):
        css_file = branding.get("custom_css_file")
        if css_file:
            p = Path(str(css_file))
            if not p.is_absolute():
                p = profile_path.parent / p
            if p.is_symlink() or not p.is_file():
                return None, "custom_css_file_missing_or_symlink"
            css_text = p.read_text(encoding="utf-8")
            ok, err = validate_custom_css(css_text)
            if not ok:
                return None, err
            branding = {**branding, "CustomCss": css_text}
        elif isinstance(branding.get("CustomCss"), str):
            ok, err = validate_custom_css(branding["CustomCss"])
            if not ok:
                return None, err
        data = {**data, "branding": branding}

    system = data.get("system")
    if system is not None and not isinstance(system, dict):
        return None, "system_must_be_object"
    return data, ""


_ALLOWED_BRANDING_KEYS = frozenset({"LoginDisclaimer", "CustomCss", "SplashscreenEnabled"})
_ALLOWED_SYSTEM_KEYS = frozenset(
    {
        "ServerName",
        "UICulture",
        "PreferredMetadataLanguage",
        "MetadataCountryCode",
        "QuickConnectAvailable",
        "EnableCaseSensitiveItemIds",
        "LibraryScanFanoutConcurrency",
        "ParallelImageEncodingLimit",
        "MinResumePct",
        "MaxResumePct",
        "MinResumeDurationSeconds",
        "EnableMetrics",
    }
)
MAX_MIN_RESUME_DURATION_SECONDS = 86400


def _validate_system_overrides(system_cfg: dict[str, Any], cur_system: dict[str, Any]) -> str:
    """Validate optional Jellyfin system settings strictly before planning or mutating."""
    for pct_key in ("MinResumePct", "MaxResumePct"):
        if pct_key in system_cfg:
            val = system_cfg[pct_key]
            if isinstance(val, bool) or not isinstance(val, int) or not (0 <= val <= 100):
                return f"invalid_system_value:{pct_key}"
    if "MinResumePct" in system_cfg or "MaxResumePct" in system_cfg:
        eff_min = system_cfg.get("MinResumePct", cur_system.get("MinResumePct"))
        eff_max = system_cfg.get("MaxResumePct", cur_system.get("MaxResumePct"))
        if (
            not isinstance(eff_min, bool)
            and isinstance(eff_min, int)
            and not isinstance(eff_max, bool)
            and isinstance(eff_max, int)
            and not (0 <= eff_min < eff_max <= 100)
        ):
            return "invalid_resume_pct_range"
    if "MinResumeDurationSeconds" in system_cfg:
        dur = system_cfg["MinResumeDurationSeconds"]
        if isinstance(dur, bool) or not isinstance(dur, int) or not (0 <= dur <= MAX_MIN_RESUME_DURATION_SECONDS):
            return "invalid_system_value:MinResumeDurationSeconds"
    if "EnableMetrics" in system_cfg and not isinstance(system_cfg["EnableMetrics"], bool):
        return "invalid_system_value:EnableMetrics"
    return ""


def plan_jellyfin_config(
    *,
    client: JellyfinApiClient,
    profile: dict[str, Any],
    snapshot_file: Optional[Path] = None,
    confirm_hash: str = "",
    apply_actions: bool = False,
) -> dict[str, Any]:
    """Preview or apply allowlisted Jellyfin branding/system configuration with plan hash."""
    res: dict[str, Any] = {
        "ok": True,
        "dry_run": not apply_actions,
        "blocked": False,
        "partial_failure": False,
        "server_id": "",
        "plan_sha256": "",
        "branding_diff": {},
        "system_diff": {},
        "applied": [],
        "errors": [],
    }
    if not client.configured:
        res.update({"ok": False, "blocked": True, "reason": "jellyfin_not_configured"})
        return res

    sys_info = client.system_info()
    server_id = str(sys_info.get("Id") or "").strip() if isinstance(sys_info, dict) else ""
    if not server_id:
        res.update({"ok": False, "blocked": True, "reason": "jellyfin_server_id_unavailable"})
        return res
    res["server_id"] = server_id

    cur_branding = client.branding_configuration() if "branding" in profile else None
    if "branding" in profile and not isinstance(cur_branding, dict):
        res.update({"ok": False, "blocked": True, "reason": "branding_configuration_unavailable"})
        return res

    cur_system = client.system_configuration() if "system" in profile else None
    if "system" in profile and not isinstance(cur_system, dict):
        res.update({"ok": False, "blocked": True, "reason": "system_configuration_unavailable"})
        return res

    desired_branding: Optional[dict[str, Any]] = None
    if isinstance(profile.get("branding"), dict) and isinstance(cur_branding, dict):
        desired_branding = dict(cur_branding)
        for k, v in profile["branding"].items():
            if k == "custom_css_file":
                continue
            if k not in _ALLOWED_BRANDING_KEYS:
                res.update({"ok": False, "blocked": True, "reason": f"disallowed_branding_key:{sanitize_text(k)}"})
                return res
            if desired_branding.get(k) != v:
                res["branding_diff"][k] = {"from": sanitize_text(desired_branding.get(k))[:80], "to": sanitize_text(v)[:80]}
                desired_branding[k] = v

    desired_system: Optional[dict[str, Any]] = None
    if isinstance(profile.get("system"), dict) and isinstance(cur_system, dict):
        desired_system = dict(cur_system)
        for k, v in profile["system"].items():
            if k not in _ALLOWED_SYSTEM_KEYS:
                res.update({"ok": False, "blocked": True, "reason": f"disallowed_system_key:{sanitize_text(k)}"})
                return res
        val_err = _validate_system_overrides(profile["system"], cur_system)
        if val_err:
            res.update({"ok": False, "blocked": True, "reason": val_err})
            return res
        for k, v in profile["system"].items():
            if desired_system.get(k) != v:
                res["system_diff"][k] = {"from": sanitize_text(desired_system.get(k))[:80], "to": sanitize_text(v)[:80]}
                desired_system[k] = v

    if not res["branding_diff"] and not res["system_diff"]:
        return res

    res["plan_sha256"] = _sha256_canonical(
        {
            "kind": "jellyfin_config_plan_v1",
            "server_id": server_id,
            "previous_branding_sha256": _sha256_canonical(cur_branding) if cur_branding is not None else "",
            "previous_system_sha256": _sha256_canonical(cur_system) if cur_system is not None else "",
            "branding_diff": res["branding_diff"],
            "system_diff": res["system_diff"],
        }
    )

    if not apply_actions:
        return res

    if (confirm_hash or "").strip().lower() != res["plan_sha256"].lower():
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "confirm_hash_mismatch"})
        return res

    if snapshot_file is None:
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "snapshot_file_required"})
        return res

    snapshot = {
        "server_id": server_id,
        "previous_branding": cur_branding,
        "previous_system": cur_system,
    }
    if not _write_json_atomic(snapshot_file, snapshot):
        res.update({"ok": False, "blocked": True, "dry_run": True, "reason": "snapshot_persist_failed"})
        return res

    if res["branding_diff"] and desired_branding is not None:
        if client.update_branding_configuration(desired_branding):
            rb_b = client.branding_configuration()
            if isinstance(rb_b, dict) and all(rb_b.get(k) == desired_branding.get(k) for k in res["branding_diff"]):
                res["applied"].append("branding")
            else:
                res["errors"].append("branding_readback_mismatch")
                res["ok"] = False
        else:
            res["errors"].append("branding_update_failed")
            res["ok"] = False

    if res["system_diff"] and desired_system is not None:
        if client.update_system_configuration(desired_system):
            rb_s = client.system_configuration()
            if isinstance(rb_s, dict) and all(rb_s.get(k) == desired_system.get(k) for k in res["system_diff"]):
                res["applied"].append("system")
            else:
                res["errors"].append("system_readback_mismatch")
                res["ok"] = False
        else:
            res["errors"].append("system_update_failed")
            res["ok"] = False

    if res["errors"] and res["applied"]:
        res["partial_failure"] = True
    return res


def rollback_preview(snapshot_path: Path) -> dict[str, Any]:
    if snapshot_path.is_symlink() or not snapshot_path.is_file():
        return {"ok": False, "error": "snapshot_missing_or_symlink"}
    try:
        data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"snapshot_invalid_json:{type(exc).__name__}"}
    if not isinstance(data, dict) or not data.get("server_id"):
        return {"ok": False, "error": "snapshot_invalid_schema"}
    return {
        "ok": True,
        "dry_run": True,
        "server_id": str(data["server_id"]),
        "has_branding_backup": isinstance(data.get("previous_branding"), dict),
        "has_system_backup": isinstance(data.get("previous_system"), dict),
        "instructions": "POST previous_branding to /System/Configuration/Branding and previous_system to /System/Configuration locally.",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Optional Jellyfin branding/dashboard/client configurator (dry-run default).")
    parser.add_argument("--profile", type=Path, help="Local JSON profile copied from templates/jellyfin/branding-profile.example.json.")
    parser.add_argument("--jellyfin-url", default=os.getenv("JELLYFIN_URL", "http://127.0.0.1:8096"))
    parser.add_argument("--snapshot-file", type=Path, default=Path("./runtime/data/jellyfin_config_snapshot.json"))
    parser.add_argument("--confirm-hash", default="")
    parser.add_argument("--apply", action="store_true", help="Apply allowlisted settings (requires --confirm-hash matching plan_sha256).")
    parser.add_argument("--rollback-preview", type=Path, help="Read-only preview of a saved snapshot.")
    args = parser.parse_args(argv)

    if args.rollback_preview:
        out = rollback_preview(args.rollback_preview)
        print(json.dumps(out, indent=2))
        return 0 if out.get("ok") else 1

    if not args.profile:
        print(json.dumps({"ok": False, "error": "--profile is required"}, indent=2), file=sys.stderr)
        return 1

    profile, err = load_profile(args.profile)
    if profile is None:
        print(json.dumps({"ok": False, "error": err}, indent=2), file=sys.stderr)
        return 1

    api_key = os.getenv("JELLYFIN_API_KEY", "").strip()
    client = JellyfinApiClient(args.jellyfin_url, api_key, http=HttpClient(user_agent="jf-config-blueprint/1.0"))
    out = plan_jellyfin_config(
        client=client,
        profile=profile,
        snapshot_file=args.snapshot_file if args.apply else None,
        confirm_hash=args.confirm_hash,
        apply_actions=args.apply,
    )
    print(json.dumps(out, indent=2))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
