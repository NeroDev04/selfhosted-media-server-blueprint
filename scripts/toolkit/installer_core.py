"""Pure, stdlib-only installer engine shared by CLI and future web control panel.

Design boundaries:
  - Zero interactive I/O (no ``input()`` calls) and zero secret storage.
  - Reuses ``setup_wizard`` detection/rendering helpers and ``sync_config``
    invariants instead of duplicating configuration logic.
  - Delegates directory/canary creation to ``scripts/setup_host.sh``.
  - Never calls ``sudo``, never modifies firewall rules, never downloads/runs
    remote scripts, and never starts containers automatically.
"""

from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import time
from typing import Any

import setup_wizard
from toolkit.http_client import sanitize_text
from toolkit.sync_config import SyncSettings

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SCHEMA_PATH = Path(__file__).resolve().with_name("installer_schema.json")
SUPPORTED_SCHEMA_VERSION = "1.1.0"
ACCEPTED_CONFIG_SCHEMA_VERSIONS = frozenset({"1.0.0", "1.1.0"})

SECRET_KEY_RE = re.compile(r"(?i)(?:api_?key|password|token|secret|webhook_url)")
UNSAFE_VALUE_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
RE_POSTER_HOST = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
RE_DOCKER_MEM = re.compile(r"^([1-9][0-9]*)([kKmMgG])$")
SUPPORTED_HOST_ACTIONS = frozenset({"prepare_directories", "create_mount_canary"})


def load_schema(schema_path: Path = DEFAULT_SCHEMA_PATH) -> dict[str, Any]:
    """Load and sanity-check the versioned installer JSON schema."""
    data = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported installer schema version: {data.get('schema_version')!r} (expected {SUPPORTED_SCHEMA_VERSION})"
        )
    for required_key in ("categories", "base_fields", "profiles", "overlays", "options", "host_actions"):
        if not isinstance(data.get(required_key), list):
            raise ValueError(f"Installer schema missing list field: {required_key}")
    return data


def _secret_key_set(schema: dict[str, Any]) -> set[str]:
    return {str(k).upper() for k in schema.get("secret_env_keys", [])}


def _is_secret_key(key: str, schema: dict[str, Any]) -> bool:
    return key.upper() in _secret_key_set(schema) or bool(SECRET_KEY_RE.search(key))


def check_prerequisites(
    *,
    meminfo_path: Path = Path("/proc/meminfo"),
    dri_path: Path = Path("/dev/dri"),
    docker_sock: Path = Path("/var/run/docker.sock"),
    nvidia_path: Path = Path("/dev/nvidia0"),
) -> dict[str, Any]:
    """Read-only prerequisite & host capability probe reusing setup_wizard."""
    host = setup_wizard.detect_host_environment(
        meminfo_path=meminfo_path,
        dri_path=dri_path,
        docker_sock=docker_sock,
        nvidia_path=nvidia_path,
    )
    docker_compose_ok = False
    if host["docker_available"]:
        try:
            cp = subprocess.run(
                ["docker", "compose", "version"],
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )
            docker_compose_ok = cp.returncode == 0
        except (OSError, subprocess.SubprocessError):
            docker_compose_ok = False

    checks: list[dict[str, Any]] = [
        {
            "id": "os",
            "title": "Operating System",
            "status": "ok" if host["os"] == "Linux" else "warn",
            "detail": f"{host['os']} ({host['machine']})" + ("" if host["os"] == "Linux" else " - verified on Linux x86_64 only"),
            "required": False,
        },
        {
            "id": "python3",
            "title": "Python 3.10+",
            "status": "ok",
            "detail": f"Python {host['python']}",
            "required": True,
        },
        {
            "id": "docker",
            "title": "Docker Engine CLI",
            "status": "ok" if host["docker_available"] else "missing",
            "detail": "docker found on PATH" if host["docker_available"] else "Install Docker Engine before starting containers",
            "required": False,
        },
        {
            "id": "docker_compose",
            "title": "Docker Compose Plugin",
            "status": "ok" if docker_compose_ok else "missing",
            "detail": "docker compose plugin available" if docker_compose_ok else "Install Docker Compose v2 plugin before starting containers",
            "required": False,
        },
        {
            "id": "bash",
            "title": "GNU Bash & POSIX sh",
            "status": "ok" if (shutil.which("bash") and shutil.which("sh")) else "missing",
            "detail": "bash/sh available" if (shutil.which("bash") and shutil.which("sh")) else "Required for helper scripts (setup_host.sh, backup_configs.sh)",
            "required": False,
        },
        {
            "id": "tar_gzip",
            "title": "tar & gzip",
            "status": "ok" if (shutil.which("tar") and shutil.which("gzip")) else "missing",
            "detail": "tar/gzip available" if (shutil.which("tar") and shutil.which("gzip")) else "Required for backup_configs.sh / restore_from_backup.sh",
            "required": False,
        },
        {
            "id": "ffprobe",
            "title": "ffprobe (optional)",
            "status": "ok" if host["ffprobe_available"] else "warn",
            "detail": "available for media_audit.py --probe" if host["ffprobe_available"] else "not installed (only needed for optional ffprobe audits)",
            "required": False,
        },
        {
            "id": "rclone",
            "title": "rclone (optional)",
            "status": "ok" if shutil.which("rclone") else "warn",
            "detail": "available for optional encrypted off-site backups" if shutil.which("rclone") else "not installed (only needed for optional off-site backups)",
            "required": False,
        },
    ]
    host["docker_compose_available"] = docker_compose_ok
    host["recommended_tier"] = setup_wizard.recommend_hardware_tier(host["mem_total_mib"])
    host["suggested_gpu_overlay"] = setup_wizard.recommend_gpu_overlay(
        host["dri_devices"], bool(host.get("nvidia_device"))
    )
    return {
        "schema_version": SUPPORTED_SCHEMA_VERSION,
        "host": host,
        "checks": checks,
    }


def default_config(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a clean, safe default configuration matching .env.example."""
    base = {f["id"]: copy.deepcopy(f["default"]) for f in schema["base_fields"]}
    options = {o["id"]: copy.deepcopy(o["default"]) for o in schema["options"]}
    host_actions = {h["id"]: bool(h["default"]) for h in schema["host_actions"]}
    return {
        "schema_version": schema["schema_version"],
        "base": base,
        "profiles": [],
        "overlays": [],
        "options": options,
        "host_actions": host_actions,
    }


def _scan_for_secrets(obj: Any, schema: dict[str, Any], prefix: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_s = str(k)
            path = f"{prefix}.{key_s}" if prefix else key_s
            if _is_secret_key(key_s, schema):
                found.append(path)
            else:
                found.extend(_scan_for_secrets(v, schema, path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            found.extend(_scan_for_secrets(item, schema, f"{prefix}[{idx}]"))
    return found


def normalize_config(raw: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """Merge a partial config dict onto safe defaults without injecting secrets."""
    cfg = default_config(schema)
    if not isinstance(raw, dict):
        raise ValueError("Configuration must be a JSON object.")
    secret_hits = _scan_for_secrets(raw, schema)
    if secret_hits:
        raise ValueError(
            "Secrets are forbidden in installer config/state files: " + ", ".join(secret_hits)
        )
    allowed_top = {"schema_version", "base", "profiles", "overlays", "options", "host_actions"}
    unknown_top = sorted(set(raw.keys()) - allowed_top)
    if unknown_top:
        raise ValueError(f"Unknown top-level config keys: {', '.join(unknown_top)}")
    if "schema_version" in raw and (
        not isinstance(raw["schema_version"], str)
        or raw["schema_version"] not in ACCEPTED_CONFIG_SCHEMA_VERSIONS
    ):
        raise ValueError(
            f"Unsupported config schema_version: {raw['schema_version']!r} (expected one of {', '.join(sorted(ACCEPTED_CONFIG_SCHEMA_VERSIONS))})"
        )

    if "base" in raw:
        if not isinstance(raw["base"], dict):
            raise ValueError("config.base must be an object.")
        base_ids = {f["id"] for f in schema["base_fields"]}
        unknown_base = sorted(set(raw["base"].keys()) - base_ids)
        if unknown_base:
            raise ValueError(f"Unknown base config keys: {', '.join(unknown_base)}")
        cfg["base"].update(raw["base"])

    for list_key in ("profiles", "overlays"):
        if list_key in raw:
            if not isinstance(raw[list_key], list) or not all(isinstance(x, str) for x in raw[list_key]):
                raise ValueError(f"config.{list_key} must be a list of strings.")
            # Preserve order while deduplicating
            seen: set[str] = set()
            deduped: list[str] = []
            for item in raw[list_key]:
                clean = item.strip()
                if clean and clean not in seen:
                    seen.add(clean)
                    deduped.append(clean)
            cfg[list_key] = deduped

    if "options" in raw:
        if not isinstance(raw["options"], dict):
            raise ValueError("config.options must be an object.")
        opt_ids = {o["id"] for o in schema["options"]}
        unknown_opts = sorted(set(raw["options"].keys()) - opt_ids)
        if unknown_opts:
            raise ValueError(f"Unknown option keys: {', '.join(unknown_opts)}")
        cfg["options"].update(raw["options"])

    if "host_actions" in raw:
        if not isinstance(raw["host_actions"], dict):
            raise ValueError("config.host_actions must be an object.")
        ha_ids = {h["id"] for h in schema["host_actions"]}
        unknown_ha = sorted(set(raw["host_actions"].keys()) - ha_ids)
        if unknown_ha:
            raise ValueError(f"Unknown host_actions keys: {', '.join(unknown_ha)}")
        cfg["host_actions"].update(raw["host_actions"])

    return cfg


def load_config_file(path: Path, schema: dict[str, Any]) -> dict[str, Any]:
    """Load and normalize a JSON config/state file (rejecting secrets & unknown keys)."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return normalize_config(raw, schema)


def _check_typed_value(field: dict[str, Any], value: Any, scope: str) -> str | None:
    ftype = field["type"]
    fid = field["id"]
    if ftype == "bool":
        if not isinstance(value, bool):
            return f"{scope}.{fid} must be a boolean."
    elif ftype == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            return f"{scope}.{fid} must be an integer."
        if "min" in field and value < field["min"]:
            return f"{scope}.{fid} must be >= {field['min']}."
        if "max" in field and value > field["max"]:
            return f"{scope}.{fid} must be <= {field['max']}."
    elif ftype == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"{scope}.{fid} must be a number."
        if "min" in field and float(value) < float(field["min"]):
            return f"{scope}.{fid} must be >= {field['min']}."
        if "max" in field and float(value) > float(field["max"]):
            return f"{scope}.{fid} must be <= {field['max']}."
    elif ftype == "enum":
        choices = field.get("choices", [])
        if value not in choices:
            return f"{scope}.{fid} must be one of: {', '.join(str(c) for c in choices)}."
    elif ftype in ("string", "path"):
        if not isinstance(value, str):
            return f"{scope}.{fid} must be a string."
        if UNSAFE_VALUE_RE.search(value):
            return f"{scope}.{fid} contains invalid control characters or newlines."
        if field.get("required") and not value.strip():
            return f"{scope}.{fid} is required and cannot be empty."
        if "=" in value and ftype == "path":
            return f"{scope}.{fid} must not contain '='."
    return None


def validate_config(config: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """Validate types, dependencies, conflicts, storage hysteresis, and risk confirmations."""
    errors: list[str] = []
    warnings: list[str] = []
    confirmations: list[dict[str, str]] = []

    try:
        cfg = normalize_config(config, schema)
    except ValueError as exc:
        return {
            "valid": False,
            "errors": [str(exc)],
            "warnings": [],
            "requires_confirmations": [],
        }

    base = cfg["base"]
    profiles = set(cfg["profiles"])
    overlays = set(cfg["overlays"])
    options = cfg["options"]
    host_actions = cfg["host_actions"]

    profile_map = {p["id"]: p for p in schema["profiles"]}
    overlay_map = {o["id"]: o for o in schema["overlays"]}
    option_map = {o["id"]: o for o in schema["options"]}
    ha_map = {h["id"]: h for h in schema["host_actions"]}

    for field in schema["base_fields"]:
        err = _check_typed_value(field, base.get(field["id"]), "base")
        if err:
            errors.append(err)

    if isinstance(base.get("bind_address"), str):
        bind = base["bind_address"].strip()
        if bind and bind not in ("127.0.0.1", "::1", "localhost"):
            warnings.append(
                f"base.bind_address={bind!r} exposes ports beyond loopback; ensure firewall/TLS/auth are configured."
            )
            confirmations.append(
                {
                    "id": "base.bind_address",
                    "risk_level": "high",
                    "reason": f"Non-loopback BIND_ADDRESS ({bind}) exposes container ports beyond localhost.",
                }
            )

    for pid in cfg["profiles"]:
        if pid not in profile_map:
            errors.append(f"Unknown profile: {pid!r}")
            continue
        meta = profile_map[pid]
        if meta.get("requires_confirmation"):
            confirmations.append(
                {
                    "id": f"profile.{pid}",
                    "risk_level": meta.get("risk_level", "medium"),
                    "reason": meta.get("impact", meta["title"]),
                }
            )

    for oid in cfg["overlays"]:
        if oid not in overlay_map:
            errors.append(f"Unknown overlay: {oid!r}")
            continue
        meta = overlay_map[oid]
        for conflict in meta.get("conflicts_with", []):
            if conflict in overlays and oid < conflict:
                errors.append(f"Overlays {oid!r} and {conflict!r} conflict and cannot both be enabled.")
        req_any = meta.get("requires_any_profiles", [])
        if req_any and not (profiles & set(req_any)):
            errors.append(
                f"Overlay {oid!r} requires at least one of these profiles: {', '.join(req_any)}."
            )
        for rp in meta.get("requires_profiles", []):
            if rp not in profiles:
                errors.append(f"Overlay {oid!r} requires profile {rp!r}.")
        if meta.get("requires_confirmation"):
            confirmations.append(
                {
                    "id": f"overlay.{oid}",
                    "risk_level": meta.get("risk_level", "medium"),
                    "reason": meta.get("impact", meta["title"]),
                }
            )

    for opt_id, opt_val in options.items():
        meta = option_map[opt_id]
        err = _check_typed_value(meta, opt_val, "options")
        if err:
            errors.append(err)
            continue

        is_non_default = opt_val != meta["default"]
        is_enabled_bool = meta["type"] == "bool" and opt_val is True

        if is_non_default:
            for rp in meta.get("requires_profiles", []):
                if rp not in profiles:
                    errors.append(f"Option {opt_id!r} requires profile {rp!r}.")
            for ro in meta.get("requires_options", []):
                if not bool(options.get(ro)):
                    errors.append(f"Option {opt_id!r} requires option {ro!r} to be enabled.")
            for r_key, r_val in meta.get("requires_option_values", {}).items():
                if options.get(r_key) != r_val:
                    errors.append(
                        f"Option {opt_id!r} requires option {r_key!r} to equal {r_val!r}."
                    )
            for rov in meta.get("requires_overlays", []):
                if rov not in overlays:
                    errors.append(f"Option {opt_id!r} requires overlay {rov!r}.")

        if meta.get("requires_confirmation") and is_non_default and is_enabled_bool:
            confirmations.append(
                {
                    "id": f"option.{opt_id}",
                    "risk_level": meta.get("risk_level", "medium"),
                    "reason": meta.get("impact", meta["title"]),
                }
            )
        if "requires_confirmation_when_value" in meta and opt_val == meta["requires_confirmation_when_value"]:
            confirmations.append(
                {
                    "id": f"option.{opt_id}",
                    "risk_level": meta.get("risk_level", "high"),
                    "reason": meta.get("impact", meta["title"]),
                }
            )
        if "warn_when_value" in meta and opt_val == meta["warn_when_value"]:
            warnings.append(f"options.{opt_id}={opt_val!r}: {meta.get('impact', meta['title'])}")

    if options.get("media_sync_live_cards_minimize_data") is False:
        warnings.append(
            "MEDIA_SYNC_LIVE_CARDS_MINIMIZE_DATA=false may expose release names and paths in webhook messages."
        )

    raw_poster_hosts = options.get("media_sync_live_cards_poster_hosts")
    if isinstance(raw_poster_hosts, str) and raw_poster_hosts.strip():
        for raw_host in raw_poster_hosts.split(","):
            h = raw_host.strip()
            if not h or "*" in h or not RE_POSTER_HOST.match(h):
                errors.append(
                    "options.media_sync_live_cards_poster_hosts must contain comma-separated exact hostnames only (no wildcards, schemes, or paths)."
                )
                break

    raw_rec_mem = options.get("recyclarr_mem_limit")
    if isinstance(raw_rec_mem, str):
        m_mem = RE_DOCKER_MEM.match(raw_rec_mem.strip())
        if not m_mem:
            errors.append(
                "options.recyclarr_mem_limit must use a positive integer with k, m, or g suffix (e.g. 384m)."
            )
        else:
            qty, unit = int(m_mem.group(1)), m_mem.group(2).lower()
            mib = (qty / 1024.0) if unit == "k" else (qty * 1024.0 if unit == "g" else float(qty))
            if mib < 384.0:
                warnings.append(
                    "RECYCLARR_MEM_LIMIT below 384m may cause cgroup OOMKilled (exit 137) during `recyclarr sync --preview`."
                )

    for ha_id, enabled in host_actions.items():
        if not isinstance(enabled, bool):
            errors.append(f"host_actions.{ha_id} must be a boolean.")
            continue
        if enabled:
            meta = ha_map[ha_id]
            for req_ha in meta.get("requires_host_actions", []):
                if not host_actions.get(req_ha):
                    errors.append(f"Host action {ha_id!r} requires {req_ha!r} to be enabled.")

    # Reuse SyncSettings hysteresis validation directly so rules never diverge.
    s1 = float(options.get("storage_stage1_trigger_pct", 80.0)) if isinstance(options.get("storage_stage1_trigger_pct"), (int, float)) else 80.0
    s2 = float(options.get("storage_stage2_trigger_pct", 90.0)) if isinstance(options.get("storage_stage2_trigger_pct"), (int, float)) else 90.0
    s3 = float(options.get("storage_stage3_trigger_pct", 95.0)) if isinstance(options.get("storage_stage3_trigger_pct"), (int, float)) else 95.0
    sync_probe = SyncSettings(
        notify_format=str(options.get("notify_format", "generic")),
        discord_card_style=str(options.get("discord_card_style", "modern") or "modern").lower(),
        storage_stage1_trigger_pct=s1,
        storage_stage1_target_pct=max(0.5, s1 - 5.0),
        storage_stage2_trigger_pct=s2,
        storage_stage2_target_pct=max(0.5, s2 - 5.0),
        storage_stage3_trigger_pct=s3,
        storage_stage3_target_pct=max(0.5, s3 - 3.0),
    )
    errors.extend(sync_probe.validate())

    # Advisory mount-separation check (read-only)
    if base.get("data_root") and base.get("media_dir"):
        sep, sep_reason = setup_wizard.detect_storage_separation(
            str(base["data_root"]), str(base["media_dir"])
        )
        if base.get("mount_guard_require_separate_device") is True and sep is False:
            warnings.append(
                f"MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true but DATA_ROOT and MEDIA_DIR currently share a device ({sep_reason}). "
                "Mount a dedicated media drive before starting containers or set this to false for single-disk testing."
            )

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "requires_confirmations": confirmations,
    }


def _parse_env_file_map(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v
    return values


def _format_env_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def build_compose_command_multi(profiles: list[str], overlay_files: list[str]) -> str:
    parts = ["docker compose", "-f docker-compose.yml"]
    for ov in overlay_files:
        parts.append(f"-f {ov}")
    for prof in profiles:
        parts.append(f"--profile {prof}")
    parts.append("up -d")
    return " ".join(parts)


def _compute_env_overrides(
    cfg: dict[str, Any],
    schema: dict[str, Any],
    host: dict[str, Any],
) -> tuple[dict[str, str], str, dict[str, str]]:
    tier_choice = cfg["base"]["tier"]
    tier = (
        setup_wizard.recommend_hardware_tier(host.get("mem_total_mib"))
        if tier_choice == "auto"
        else str(tier_choice)
    )
    limits = setup_wizard.recommend_service_limits(tier, int(host.get("cpu_count") or 1))
    overrides: dict[str, str] = {
        "PUID": str(host.get("puid", 1000)),
        "PGID": str(host.get("pgid", 1000)),
        **limits,
    }
    if host.get("video_gid"):
        overrides["VIDEO_GID"] = str(host["video_gid"])
    if host.get("render_gid"):
        overrides["RENDER_GID"] = str(host["render_gid"])
    if host.get("docker_gid") and any(p in cfg["profiles"] for p in ("monitoring", "updates")):
        overrides["DOCKER_GID"] = str(host["docker_gid"])

    for field in schema["base_fields"]:
        ek = field.get("env_key")
        if ek:
            overrides[ek] = _format_env_value(cfg["base"][field["id"]])

    for opt in schema["options"]:
        ek = opt["env_key"]
        val = cfg["options"][opt["id"]]
        overrides[ek] = _format_env_value(val)
        if opt["id"] == "storage_stage1_trigger_pct":
            overrides["STORAGE_STAGE1_TARGET_PCT"] = f"{max(0.5, float(val) - 5.0):.1f}"
        elif opt["id"] == "storage_stage2_trigger_pct":
            overrides["STORAGE_STAGE2_TARGET_PCT"] = f"{max(0.5, float(val) - 5.0):.1f}"
        elif opt["id"] == "storage_stage3_trigger_pct":
            overrides["STORAGE_STAGE3_TARGET_PCT"] = f"{max(0.5, float(val) - 3.0):.1f}"

    # Reuse setup_wizard internal Docker URL helper when automation/requests enabled
    overrides.update(setup_wizard.build_internal_url_overrides(cfg["profiles"]))
    # Ensure no secret key ever leaks into computed overrides
    for k in list(overrides):
        if _is_secret_key(k, schema):
            overrides.pop(k, None)
    return overrides, tier, limits


def _planned_directories(cfg: dict[str, Any]) -> list[str]:
    base = cfg["base"]
    dirs = [
        base["config_dir"],
        f"{base['config_dir']}/jellyfin",
        base["data_root"],
        f"{base['data_root']}/media",
        base["media_dir"],
        f"{base['media_dir']}/movies",
        f"{base['media_dir']}/tv",
        base["transcode_dir"],
        base["backup_dir"],
    ]
    prof_subdirs = {
        "media-management": ["radarr", "sonarr", "bazarr"],
        "usenet": ["sabnzbd", "prowlarr"],
        "requests": ["seerr"],
        "retention": ["maintainerr"],
        "quality-profiles": ["recyclarr"],
        "monitoring": ["beszel", "beszel_agent"],
        "updates": ["diun"],
        "remote-tailscale": ["tailscale"],
        "tools": ["code-server"],
        "proxy": ["caddy", "caddy/data", "caddy/config"],
    }
    for prof in cfg["profiles"]:
        for sub in prof_subdirs.get(prof, []):
            dirs.append(f"{base['config_dir']}/{sub}")
        if prof == "usenet":
            dirs.extend([f"{base['data_root']}/usenet/incomplete", f"{base['data_root']}/usenet/complete"])
    return dirs


def _env_values_equal(left: str | None, right: str | None) -> bool:
    """Compare .env values treating numerically equal floats/ints (e.g. '80' vs '80.0') as unchanged."""
    if left is None or right is None:
        return left == right
    a = left.strip()
    b = right.strip()
    if a == b:
        return True
    num_re = re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
    if num_re.fullmatch(a) and num_re.fullmatch(b):
        fa, fb = float(a), float(b)
        if math.isfinite(fa) and math.isfinite(fb):
            return fa == fb
    return False


def read_subuid_range(username: str | None = None, subuid_path: Path = Path("/etc/subuid")) -> tuple[int, int] | None:
    """Read invoking user's /etc/subuid range (start, count) read-only for rootless diagnostics."""
    if subuid_path.is_symlink() or not subuid_path.is_file():
        return None
    uid = os.geteuid()
    uid_str = str(uid)
    user = username
    if user is None:
        try:
            user = pwd.getpwuid(uid).pw_name
        except KeyError:
            user = os.getenv("USER") or ""
    try:
        for raw in subuid_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(":")
            if len(parts) != 3:
                continue
            name, start_s, count_s = parts
            if name in (user, uid_str) and start_s.isdigit() and count_s.isdigit():
                start_i, count_i = int(start_s), int(count_s)
                if count_i > 0:
                    return start_i, count_i
    except OSError:
        return None
    return None


def detect_docker_rootless(
    *,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    subuid_path: Path = Path("/etc/subuid"),
) -> dict[str, Any]:
    """Detect whether the local Docker daemon runs in rootless mode (strictly read-only)."""
    info: dict[str, Any] = {"rootless": False, "subuid_start": None, "subuid_count": None}
    if not which("docker"):
        return info
    try:
        cp = runner(
            ["docker", "info", "--format", "{{json .SecurityOptions}}"],
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if cp.returncode == 0:
            raw = (cp.stdout or "").strip()
            if "rootless" in raw.lower():
                info["rootless"] = True
    except (OSError, subprocess.SubprocessError):
        pass
    if info["rootless"]:
        rng = read_subuid_range(subuid_path=subuid_path)
        if rng is not None:
            info["subuid_start"], info["subuid_count"] = rng
    return info


def build_plan(
    config: dict[str, Any],
    schema: dict[str, Any],
    *,
    env_example: Path = REPO_ROOT / ".env.example",
    env_output: Path = REPO_ROOT / ".env",
    state_output: Path = REPO_ROOT / "runtime" / "installer-state.json",
    host_info: dict[str, Any] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Build a deterministic, secret-free installation plan JSON."""
    validation = validate_config(config, schema)
    cfg = normalize_config(config, schema) if validation["valid"] or isinstance(config, dict) else default_config(schema)
    host = host_info if host_info is not None else check_prerequisites()["host"]
    overrides, tier, limits = _compute_env_overrides(cfg, schema, host)

    overlay_map = {o["id"]: o for o in schema["overlays"]}
    overlay_files = [overlay_map[oid]["file"] for oid in cfg["overlays"] if oid in overlay_map]
    compose_cmd = build_compose_command_multi(cfg["profiles"], overlay_files)

    existing_env_exists = env_output.is_file()
    existing_env_map = _parse_env_file_map(env_output) if existing_env_exists else {}
    preserved_secret_keys = sorted(
        k for k, v in existing_env_map.items() if _is_secret_key(k, schema) and v != ""
    )

    template_map = _parse_env_file_map(env_example) if env_example.is_file() else {}
    changed_non_default: dict[str, str] = {}
    for k, v in sorted(overrides.items()):
        if not _env_values_equal(template_map.get(k), v):
            changed_non_default[k] = v

    profile_map = {p["id"]: p for p in schema["profiles"]}
    manual_steps: list[str] = [
        "Review generated .env and enter any required API keys, tokens, or webhook URLs locally (never share .env).",
        "Verify mount canary files (.mount_ok) exist on your mounted storage before starting containers.",
        f"Start your selected stack manually after review: {compose_cmd}",
    ]
    for pid in cfg["profiles"]:
        manual_steps.extend(profile_map.get(pid, {}).get("manual_steps", []))
    for oid in cfg["overlays"]:
        manual_steps.extend(overlay_map.get(oid, {}).get("manual_steps", []))
    if "automation" in cfg["profiles"]:
        manual_steps.append("Verify media-sync config with `python3 scripts/media_sync.py --config-check`.")

    return {
        "schema_version": schema["schema_version"],
        "dry_run": bool(dry_run),
        "validation": validation,
        "env_example": str(env_example),
        "env_output": str(env_output),
        "state_output": str(state_output),
        "existing_env_detected": existing_env_exists,
        "existing_env_preserved_secrets_count": len(preserved_secret_keys),
        "resource_tier": tier,
        "jellyfin_limits": {
            "memory": limits["JELLYFIN_MEM_LIMIT"],
            "reservation": limits["JELLYFIN_MEM_RESERVATION"],
            "cpus": limits["JELLYFIN_CPUS"],
        },
        "profiles": cfg["profiles"],
        "overlays": cfg["overlays"],
        "overlay_files": overlay_files,
        "compose_command": compose_cmd,
        "env_overrides": overrides,
        "env_changes_vs_example": changed_non_default,
        "host_actions": cfg["host_actions"],
        "directories_planned": _planned_directories(cfg) if cfg["host_actions"].get("prepare_directories") else [],
        "manual_next_steps": manual_steps,
    }


def recovery_path_for(state_output: Path) -> Path:
    """Sibling 0600 recovery journal path for an installer state file."""
    return state_output.parent / f"{state_output.name}.recovery.json"


def lock_path_for(state_output: Path) -> Path:
    """Sibling 0600 exclusive flock file path for concurrent apply/resume protection."""
    return state_output.parent / f"{state_output.name}.lock"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_plan_sha256(plan: dict[str, Any]) -> str:
    """Deterministic SHA-256 over canonical non-secret plan fields (independent of dry_run)."""
    canonical = {
        "schema_version": plan.get("schema_version"),
        "resource_tier": plan.get("resource_tier"),
        "profiles": list(plan.get("profiles") or []),
        "overlays": list(plan.get("overlays") or []),
        "overlay_files": list(plan.get("overlay_files") or []),
        "compose_command": plan.get("compose_command"),
        "env_overrides": plan.get("env_overrides") or {},
        "host_actions": plan.get("host_actions") or {},
        "directories_planned": list(plan.get("directories_planned") or []),
    }
    return _sha256_text(json.dumps(canonical, sort_keys=True, separators=(",", ":")))


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _atomic_write_private(path: Path, content: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to write to symlink target: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        if tmp.exists() or tmp.is_symlink():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def read_recovery_state(state_output: Path) -> dict[str, Any]:
    """Read the sibling recovery journal read-only without mutating or echoing secrets."""
    rpath = recovery_path_for(state_output)
    if rpath.is_symlink():
        return {
            "exists": True,
            "path": str(rpath),
            "symlink": True,
            "corrupt": False,
            "data": None,
            "error": f"Recovery journal is a symlink (refused): {rpath}",
        }
    if not rpath.exists():
        return {
            "exists": False,
            "path": str(rpath),
            "symlink": False,
            "corrupt": False,
            "data": None,
            "error": "",
        }
    if not rpath.is_file():
        return {
            "exists": True,
            "path": str(rpath),
            "symlink": False,
            "corrupt": True,
            "data": None,
            "error": f"Recovery journal is not a regular file: {rpath}",
        }
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(rpath), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {
            "exists": True,
            "path": str(rpath),
            "symlink": False,
            "corrupt": True,
            "data": None,
            "error": f"Recovery journal unreadable/corrupt: {sanitize_text(type(exc).__name__)}",
        }
    if not isinstance(data, dict) or not isinstance(data.get("install_in_progress"), bool):
        return {
            "exists": True,
            "path": str(rpath),
            "symlink": False,
            "corrupt": True,
            "data": None,
            "error": "Recovery journal missing required install_in_progress boolean.",
        }
    return {
        "exists": True,
        "path": str(rpath),
        "symlink": False,
        "corrupt": False,
        "data": data,
        "error": "",
    }


class _ApplyLock:
    """Non-blocking exclusive 0600 flock guard preventing concurrent apply/resume runs."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    def __enter__(self) -> "_ApplyLock":
        if self.lock_path.is_symlink():
            raise ValueError(f"Refusing symlink lock file: {self.lock_path}")
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(self.lock_path), flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise RuntimeError(
                f"Another apply or resume process currently holds the lock: {self.lock_path}"
            ) from None
        except Exception:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


def _merge_preserving_existing_secrets(
    base_rendered: str,
    existing_env_path: Path,
    schema: dict[str, Any],
) -> str:
    """Keep any already-configured local secret values verbatim without printing or logging them."""
    existing = _parse_env_file_map(existing_env_path)
    secret_overrides = {
        k: v for k, v in existing.items() if _is_secret_key(k, schema) and v != ""
    }
    if not secret_overrides:
        return base_rendered
    return setup_wizard.render_env_content(base_rendered, secret_overrides)


def apply_plan(
    config: dict[str, Any],
    schema: dict[str, Any],
    *,
    env_example: Path = REPO_ROOT / ".env.example",
    env_output: Path = REPO_ROOT / ".env",
    state_output: Path = REPO_ROOT / "runtime" / "installer-state.json",
    repo_root: Path = REPO_ROOT,
    host_info: dict[str, Any] | None = None,
    dry_run: bool = True,
    allow_overwrite: bool = False,
    confirm_risky: bool = False,
    run_host_setup: bool = True,
    resume: bool = False,
    step_hook: Any = None,
) -> dict[str, Any]:
    """Validate and optionally apply the installation plan atomically with mode 0600 and recovery journal."""
    plan = build_plan(
        config,
        schema,
        env_example=env_example,
        env_output=env_output,
        state_output=state_output,
        host_info=host_info,
        dry_run=dry_run,
    )
    plan_hash = compute_plan_sha256(plan)
    plan["plan_sha256"] = plan_hash
    rpath = recovery_path_for(state_output)
    lpath = lock_path_for(state_output)

    result: dict[str, Any] = {
        "applied": False,
        "dry_run": bool(dry_run),
        "plan": plan,
        "actions_taken": [],
        "backup_env_path": "",
        "recovery_path": str(rpath),
        "resumed": bool(resume),
        "error": "",
    }
    validation = plan["validation"]
    if not validation["valid"]:
        result["error"] = "Configuration validation failed."
        return result

    if validation["requires_confirmations"] and not confirm_risky and not dry_run:
        result["error"] = "Risky/destructive options require explicit confirmation (--confirm-risky)."
        return result

    if dry_run:
        result["actions_taken"].append("dry_run_only_no_changes")
        return result

    if not env_example.is_file():
        result["error"] = f".env.example not found at {env_example}"
        return result

    for target_label, target_path in (
        (".env", env_output),
        ("state", state_output),
        ("recovery journal", rpath),
        ("lock file", lpath),
    ):
        if target_path.is_symlink():
            raise ValueError(f"Refusing to write to symlink target ({target_label}): {target_path}")

    def _emit_hook(phase: str) -> None:
        if step_hook is not None:
            step_hook(phase)

    try:
        with _ApplyLock(lpath):
            rec_info = read_recovery_state(state_output)
            if rec_info["symlink"] or rec_info["corrupt"]:
                result["error"] = rec_info["error"]
                return result

            prev_data = rec_info["data"] if rec_info["exists"] else None
            prev_incomplete = bool(prev_data and prev_data.get("install_in_progress"))
            if prev_incomplete and not resume:
                phase = str(prev_data.get("phase") or "unknown")
                result["error"] = (
                    f"Previous apply is incomplete (phase={phase}). "
                    "Run `python3 scripts/install.py --doctor` and pass `--resume --apply` explicitly with the matching config."
                )
                return result

            if resume and prev_incomplete:
                if prev_data.get("plan_sha256") != plan_hash:
                    result["error"] = (
                        "Cannot resume: configuration/plan hash differs from the interrupted apply."
                    )
                    return result
                cur_env_sha = _sha256_file(env_output)
                allowed_env_shas = {
                    s
                    for s in (
                        str(prev_data.get("env_sha256_before") or ""),
                        str(prev_data.get("env_sha256_after") or ""),
                    )
                    if s
                }
                if env_output.exists() and allowed_env_shas and cur_env_sha not in allowed_env_shas:
                    result["error"] = (
                        "Cannot resume: existing .env was modified externally after the interrupted apply."
                    )
                    return result
                recorded_state_sha = str(prev_data.get("state_sha256_after") or "")
                if state_output.exists() and recorded_state_sha and _sha256_file(state_output) != recorded_state_sha:
                    result["error"] = (
                        "Cannot resume: existing state file was modified externally after the interrupted apply."
                    )
                    return result

            resuming_same = bool(resume and prev_incomplete)
            completed: list[str] = list(prev_data.get("completed_steps") or []) if resuming_same else []
            if "lock_acquired" not in completed:
                completed.append("lock_acquired")

            env_exists = env_output.exists()
            env_sha_before = (
                str(prev_data.get("env_sha256_before") or "")
                if resuming_same
                else (_sha256_file(env_output) if env_exists else "")
            )
            env_already_written = (
                resuming_same
                and "env_written" in completed
                and env_exists
                and _sha256_file(env_output) == str(prev_data.get("env_sha256_after") or "")
            )
            if env_exists and not env_already_written and not allow_overwrite:
                result["error"] = f"{env_output} already exists. Refusing to overwrite without --allow-overwrite."
                return result

            journal: dict[str, Any] = {
                "schema_version": schema["schema_version"],
                "install_in_progress": True,
                "phase": "started",
                "plan_sha256": plan_hash,
                "env_output": str(env_output),
                "env_sha256_before": env_sha_before,
                "env_sha256_after": str(prev_data.get("env_sha256_after") or "") if resuming_same else "",
                "state_sha256_after": str(prev_data.get("state_sha256_after") or "") if resuming_same else "",
                "backup_env_path": str(prev_data.get("backup_env_path") or "") if resuming_same else "",
                "completed_steps": completed,
                "pid": os.getpid(),
                "started_at": str(prev_data.get("started_at") or _utc_now_iso()) if resuming_same else _utc_now_iso(),
                "updated_at": _utc_now_iso(),
                "completed_at": None,
                "error": "",
            }

            def _save_journal(phase: str, *, err: str = "", in_progress: bool = True) -> None:
                journal["phase"] = phase
                journal["install_in_progress"] = in_progress
                journal["updated_at"] = _utc_now_iso()
                journal["error"] = sanitize_text(err)[:240]
                if not in_progress:
                    journal["completed_at"] = journal["updated_at"]
                _atomic_write_private(rpath, json.dumps(journal, indent=2, sort_keys=True) + "\n")

            # Mark install_in_progress BEFORE the first mutation
            _save_journal("started")
            _emit_hook("started")

            try:
                # Step 1: backup existing .env once
                existing_backup = Path(journal["backup_env_path"]) if journal["backup_env_path"] else None
                if env_exists and allow_overwrite and not env_already_written:
                    if (
                        resuming_same
                        and "env_backed_up" in completed
                        and existing_backup is not None
                        and existing_backup.is_file()
                        and not existing_backup.is_symlink()
                    ):
                        result["backup_env_path"] = str(existing_backup)
                        result["actions_taken"].append(f"reused_existing_backup:{existing_backup}")
                    else:
                        ts = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
                        bak_path = env_output.parent / f"{env_output.name}.bak.{ts}"
                        _atomic_write_private(bak_path, env_output.read_text(encoding="utf-8", errors="replace"))
                        journal["backup_env_path"] = str(bak_path)
                        if "env_backed_up" not in completed:
                            completed.append("env_backed_up")
                        result["backup_env_path"] = str(bak_path)
                        result["actions_taken"].append(f"backed_up_existing_env:{bak_path}")
                        _save_journal("env_backed_up")
                        _emit_hook("env_backed_up")
                elif journal["backup_env_path"]:
                    result["backup_env_path"] = journal["backup_env_path"]

                # Step 2: write .env atomically (0600) while preserving existing local secrets
                if env_already_written:
                    result["actions_taken"].append(f"skipped_already_written_env:{env_output}")
                else:
                    rendered = setup_wizard.render_env_content(
                        env_example.read_text(encoding="utf-8"),
                        plan["env_overrides"],
                    )
                    if env_exists:
                        rendered = _merge_preserving_existing_secrets(rendered, env_output, schema)
                    _atomic_write_private(env_output, rendered)
                    journal["env_sha256_after"] = _sha256_file(env_output)
                    if "env_written" not in completed:
                        completed.append("env_written")
                    result["actions_taken"].append(f"wrote_env:{env_output} (0600)")
                    _save_journal("env_written")
                    _emit_hook("env_written")

                # Step 3: persist secret-free normalized config state (0600)
                cfg_clean = normalize_config(config, schema)
                state_already_written = (
                    resuming_same
                    and "state_written" in completed
                    and state_output.is_file()
                    and not state_output.is_symlink()
                    and _sha256_file(state_output) == journal["state_sha256_after"]
                )
                if state_already_written:
                    result["actions_taken"].append(f"skipped_already_written_state:{state_output}")
                else:
                    state_text = json.dumps(cfg_clean, indent=2, sort_keys=True) + "\n"
                    _atomic_write_private(state_output, state_text)
                    journal["state_sha256_after"] = _sha256_file(state_output)
                    if "state_written" not in completed:
                        completed.append("state_written")
                    result["actions_taken"].append(f"wrote_state:{state_output} (0600)")
                    _save_journal("state_written")
                    _emit_hook("state_written")

                # Step 4: optional host directory & DATA_ROOT canary setup
                ha = cfg_clean["host_actions"]
                if run_host_setup and ha.get("prepare_directories"):
                    if resuming_same and "host_setup_ran" in completed:
                        result["actions_taken"].append("skipped_already_ran_host_setup")
                    else:
                        setup_script = repo_root / "scripts" / "setup_host.sh"
                        if not setup_script.is_file():
                            err_msg = f"setup_host.sh not found at {setup_script}"
                            _save_journal("host_setup_failed", err=err_msg, in_progress=True)
                            result["error"] = err_msg
                            return result
                        cmd = ["bash", str(setup_script), "--apply"]
                        if cfg_clean["profiles"]:
                            cmd.extend(["--profiles", ",".join(cfg_clean["profiles"])])
                        if ha.get("create_mount_canary"):
                            cmd.append("--create-canary")
                        sub_env = {
                            **os.environ,
                            "CONFIG_DIR": cfg_clean["base"]["config_dir"],
                            "DATA_ROOT": cfg_clean["base"]["data_root"],
                            "MEDIA_DIR": cfg_clean["base"]["media_dir"],
                            "TRANSCODE_DIR": cfg_clean["base"]["transcode_dir"],
                            "BACKUP_DIR": cfg_clean["base"]["backup_dir"],
                            "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": _format_env_value(
                                cfg_clean["base"]["mount_guard_require_separate_device"]
                            ),
                        }
                        cp = subprocess.run(cmd, env=sub_env, text=True, capture_output=True, timeout=60, check=False)
                        if cp.returncode != 0:
                            rc_clean = _clean_exit_code(cp.returncode)
                            rc_txt = str(rc_clean) if rc_clean is not None else "unknown"
                            diag = classify_subprocess_failure(cp.stderr, cp.stdout)
                            err_msg = f"setup_host.sh failed (exit {rc_txt}): {diag}"
                            _save_journal("host_setup_failed", err=err_msg, in_progress=True)
                            result["error"] = err_msg
                            return result
                        if "host_setup_ran" not in completed:
                            completed.append("host_setup_ran")
                        result["actions_taken"].append("ran_setup_host_apply")
                        _save_journal("host_setup_ran")
                        _emit_hook("host_setup_ran")

                # Step 5: final integrity verification before clearing install_in_progress
                if (
                    env_output.is_symlink()
                    or not env_output.is_file()
                    or _sha256_file(env_output) != journal["env_sha256_after"]
                ):
                    err_msg = "Post-apply verification failed for .env."
                    _save_journal("verification_failed", err=err_msg, in_progress=True)
                    result["error"] = err_msg
                    return result
                if (
                    state_output.is_symlink()
                    or not state_output.is_file()
                    or _sha256_file(state_output) != journal["state_sha256_after"]
                ):
                    err_msg = "Post-apply verification failed for state file."
                    _save_journal("verification_failed", err=err_msg, in_progress=True)
                    result["error"] = err_msg
                    return result

                _save_journal("completed", err="", in_progress=False)
                _emit_hook("completed")
                result["applied"] = True
                return result
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    try:
                        _save_journal(journal["phase"], err="interrupted", in_progress=True)
                    except Exception:
                        pass
                    raise
                if isinstance(exc, subprocess.SubprocessError):
                    err_msg = f"Apply interrupted ({type(exc).__name__}): subprocess failure"
                else:
                    err_msg = f"Apply interrupted ({type(exc).__name__}): {sanitize_text(str(exc))[:200]}"
                try:
                    _save_journal(journal["phase"], err=err_msg, in_progress=True)
                except Exception:
                    pass
                result["error"] = err_msg
                return result
    except ValueError:
        raise
    except (RuntimeError, OSError) as exc:
        result["error"] = sanitize_text(str(exc))[:240]
        return result


_REQUIRED_SECRETS_BY_PROFILE: dict[str, tuple[str, ...]] = {
    "tools": ("CODE_SERVER_PASSWORD",),
    "remote-cloudflare": ("CLOUDFLARE_TUNNEL_TOKEN",),
    "monitoring": ("BESZEL_AGENT_KEY", "BESZEL_AGENT_TOKEN"),
}
_AUTOMATION_KEY_NAMES: tuple[str, ...] = (
    "JELLYFIN_API_KEY",
    "RADARR_API_KEY",
    "SONARR_API_KEY",
    "SABNZBD_API_KEY",
    "SEERR_API_KEY",
)


def parse_validated_port(raw: Any, env_key: str) -> int:
    """Validate a TCP port string/integer strictly within 1..65535."""
    if isinstance(raw, bool):
        raise ValueError(f"Invalid port value for {env_key}.")
    text = str(raw).strip()
    if not text.isdigit():
        raise ValueError(f"Invalid port value for {env_key}.")
    port = int(text)
    if not (1 <= port <= 65535):
        raise ValueError(f"Port out of range for {env_key} (must be 1..65535).")
    return port


def resolve_ports_map(
    env_map: dict[str, str],
    port_specs: dict[str, tuple[str, int]],
    *,
    os_env: dict[str, str] | None = None,
) -> dict[str, int]:
    """Resolve and strictly validate local service ports.

    Explicit priority:
      - When ``os_env`` is supplied: non-empty ``os_env[key]`` > non-empty ``env_map[key]`` > default.
      - When ``os_env`` is ``None``: strictly ``env_map[key]`` > default (no shell widening).
    """
    ports: dict[str, int] = {}
    for svc, (env_key, default_port) in port_specs.items():
        raw = ""
        if os_env is not None:
            raw = str(os_env.get(env_key) or "").strip()
        if not raw:
            raw = str(env_map.get(env_key) or "").strip()
        ports[svc] = default_port if not raw else parse_validated_port(raw, env_key)
    return ports


_FIXED_NETWORK_NAMES: tuple[str, ...] = ("media-net", "socket-proxy-net")


def _normalize_compose_project_name(raw: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "", (raw or "").strip().lower())


HOST_PORT_ENV_SPECS: dict[str, tuple[str, int]] = {
    "jellyfin": ("JELLYFIN_PORT", 8096),
    "sabnzbd": ("SABNZBD_PORT", 8080),
    "prowlarr": ("PROWLARR_PORT", 9696),
    "radarr": ("RADARR_PORT", 7878),
    "sonarr": ("SONARR_PORT", 8989),
    "bazarr": ("BAZARR_PORT", 6767),
    "seerr": ("SEERR_PORT", 5055),
    "maintainerr": ("MAINTAINERR_PORT", 6246),
    "beszel": ("BESZEL_PORT", 8090),
    "dozzle": ("DOZZLE_PORT", 8888),
    "caddy_http": ("PROXY_HTTP_PORT", 8088),
    "caddy_https": ("PROXY_HTTPS_PORT", 8448),
    "code-server": ("CODE_SERVER_PORT", 8443),
}


def active_host_port_keys(profiles: set[str], schema: dict[str, Any] | None = None) -> set[str]:
    """Return HOST_PORT_ENV_SPECS keys belonging to core Jellyfin + selected profiles."""
    sch = schema if schema is not None else load_schema()
    active_svcs: set[str] = {"jellyfin"}
    for prof_entry in sch.get("profiles", []):
        if prof_entry.get("id") in profiles:
            active_svcs.update(str(s) for s in (prof_entry.get("services") or []))
    keys: set[str] = {"jellyfin"}
    for k in HOST_PORT_ENV_SPECS:
        if k in active_svcs:
            keys.add(k)
    if "caddy" in active_svcs:
        keys.update({"caddy_http", "caddy_https"})
    return keys


def find_host_port_conflicts(
    ports_by_service: dict[str, int],
    *,
    active_services: set[str] | None = None,
    port_env_keys: dict[str, str] | None = None,
) -> list[str]:
    """Detect duplicate host ports strictly across active/selected services."""
    key_map = port_env_keys if port_env_keys is not None else {k: v[0] for k, v in HOST_PORT_ENV_SPECS.items()}
    by_port: dict[int, list[str]] = {}
    for svc, port in sorted(ports_by_service.items()):
        if active_services is not None and svc not in active_services:
            continue
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            continue
        by_port.setdefault(port, []).append(svc)
    conflicts: list[str] = []
    for port in sorted(by_port):
        svcs = by_port[port]
        if len(svcs) > 1:
            names = ", ".join(svcs)
            env_keys = ", ".join(key_map.get(s, s.upper() + "_PORT") for s in svcs)
            conflicts.append(
                f"Host port conflict on port {port}: shared by {names} ({env_keys}). "
                "Assign a unique host port to each selected service (internal container ports stay unchanged)."
            )
    return conflicts


_SUBPROCESS_ERROR_CATEGORIES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("invalid interpolation", "variable is not set", "failed to parse"), "variable interpolation error"),
    (("no such network", "failed to declare network", "network "), "network error"),
    (("yaml", "unmarshal", "mapping values", "could not find expected", "did not find expected"), "YAML syntax error"),
    (("permission denied", "eacces", "operation not permitted"), "permission denied"),
    (("no such file or directory", "not found", "enoent"), "file or path not found"),
    (("address already in use", "port is already allocated", "bind:"), "port already in use"),
    (("already in use by container", "name conflict", "is already in use"), "container or resource name conflict"),
    (("pull access denied", "manifest unknown", "toomanyrequests", "rate limit", "unauthorized"), "image registry error"),
    (("no space left on device", "enospc"), "disk space exhausted"),
    (("read-only file system", "erofs"), "read-only filesystem"),
    (("cannot connect to the docker daemon", "cannot connect to docker daemon", "is the docker daemon running"), "Docker daemon unreachable"),
)


def _clean_exit_code(returncode: Any) -> int | None:
    return returncode if type(returncode) is int else None


def classify_subprocess_failure(
    stderr: str | None,
    stdout: str | None = None,
    *,
    returncode: int | None = None,
) -> str:
    """Return a fixed, secret-free failure category; never echoes raw subprocess output."""
    raw = f"{stderr or ''}\n{stdout or ''}".lower()
    valid_rc = _clean_exit_code(returncode)
    for needles, label in _SUBPROCESS_ERROR_CATEGORIES:
        if any(needle in raw for needle in needles):
            return f"{label} (exit {valid_rc})" if valid_rc is not None else label
    if valid_rc is not None:
        return f"exit {valid_rc}; run the command locally to inspect details"
    return "run the command locally to inspect details"


def _is_network_not_found_stderr(stderr: str) -> bool:
    low = (stderr or "").lower()
    return ("no such network" in low) or ("network" in low and "not found" in low)


def _detect_compose_name_collisions(
    *,
    plan: dict[str, Any],
    env_map: dict[str, str],
    repo_root: Path,
    runner: Any,
) -> list[str]:
    """Fail-closed read-only check for fixed container/network names owned by another Compose project.

    Every verification error (non-zero exit, timeout, OSError, malformed JSON/output)
    returns a static sanitized blocker without echoing raw stderr or secrets.
    """
    proj_raw = (env_map.get("COMPOSE_PROJECT_NAME") or os.getenv("COMPOSE_PROJECT_NAME") or repo_root.name).strip()
    current_project = _normalize_compose_project_name(proj_raw)
    if not current_project:
        return ["Unable to verify fixed container/network name collisions (Compose project name is empty)."]
    schema = load_schema()
    selected_profiles = set(plan.get("profiles", []))
    expected_containers: set[str] = {"jellyfin"}
    for prof_entry in schema.get("profiles", []):
        if prof_entry.get("id") in selected_profiles:
            expected_containers.update(str(s) for s in (prof_entry.get("services") or []))

    blockers: list[str] = []
    # 1. Fixed container_name collisions (fail-closed on non-zero exit, timeout, or invalid JSON)
    try:
        cp_ps = runner(
            ["docker", "ps", "-a", "--format", "{{json .}}"],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        blockers.append("Unable to verify fixed container name collisions (docker ps failed or timed out).")
    else:
        if cp_ps.returncode != 0:
            blockers.append("Unable to verify fixed container name collisions (docker ps exited non-zero; check daemon permissions).")
        else:
            for line in (cp_ps.stdout or "").splitlines():
                line = line.strip()
                if not line:
                    continue
                if not line.startswith("{"):
                    blockers.append("Unable to verify fixed container name collisions (unexpected docker ps output).")
                    break
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    blockers.append("Unable to verify fixed container name collisions (unexpected docker ps output).")
                    break
                if not isinstance(obj, dict):
                    blockers.append("Unable to verify fixed container name collisions (unexpected docker ps output).")
                    break
                cname = str(obj.get("Names") or obj.get("Name") or "").lstrip("/").strip()
                if cname not in expected_containers:
                    continue
                labels_raw = obj.get("Labels")
                owner = ""
                if isinstance(labels_raw, str):
                    for part in labels_raw.split(","):
                        if part.startswith("com.docker.compose.project="):
                            owner = part.split("=", 1)[1].strip()
                            break
                elif isinstance(labels_raw, dict):
                    owner = str(labels_raw.get("com.docker.compose.project") or "").strip()
                owner_norm = _normalize_compose_project_name(owner)
                if owner_norm != current_project:
                    owner_desc = owner or "non-compose/unknown"
                    blockers.append(
                        f"Fixed container name collision: '{cname}' already exists under project '{owner_desc}' "
                        f"(expected '{current_project}'). Stop/remove the conflicting stack or run on an isolated host/daemon."
                    )

    # 2. Fixed network name collisions (media-net / socket-proxy-net)
    needed_nets = ["media-net"]
    if selected_profiles & {"monitoring", "updates"}:
        needed_nets.append("socket-proxy-net")
    for net_name in needed_nets:
        try:
            cp_net = runner(
                ["docker", "network", "inspect", net_name, "--format", "{{json .Labels}}"],
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            blockers.append(
                f"Unable to verify fixed network name collision for '{net_name}' (docker network inspect failed or timed out)."
            )
            continue
        if cp_net.returncode != 0:
            if _is_network_not_found_stderr(cp_net.stderr or ""):
                # Network does not exist yet on a clean host — safe.
                continue
            blockers.append(
                f"Unable to verify fixed network name collision for '{net_name}' (docker network inspect exited non-zero; check daemon permissions)."
            )
            continue
        out = (cp_net.stdout or "").strip()
        if out == "null":
            labels_obj: dict[str, Any] = {}
        elif out.startswith("{") and out.endswith("}"):
            try:
                parsed_labels = json.loads(out)
            except json.JSONDecodeError:
                blockers.append(
                    f"Unable to verify fixed network name collision for '{net_name}' (unexpected docker network inspect output)."
                )
                continue
            if not isinstance(parsed_labels, dict):
                blockers.append(
                    f"Unable to verify fixed network name collision for '{net_name}' (unexpected docker network inspect output)."
                )
                continue
            labels_obj = parsed_labels
        else:
            blockers.append(
                f"Unable to verify fixed network name collision for '{net_name}' (unexpected docker network inspect output)."
            )
            continue
        net_owner = str(labels_obj.get("com.docker.compose.project") or "").strip()
        if _normalize_compose_project_name(net_owner) != current_project:
            owner_desc = net_owner or "non-compose/unknown"
            blockers.append(
                f"Fixed network name collision: '{net_name}' already exists under project '{owner_desc}' "
                f"(expected '{current_project}'). Stop/remove the conflicting stack or run on an isolated host/daemon."
            )

    return blockers


def _compose_prefix_args(
    plan: dict[str, Any],
    *,
    env_output: Path,
    repo_root: Path,
) -> tuple[list[str], list[str]]:
    base_compose = repo_root / "docker-compose.yml"
    cmd = ["docker", "compose", "--env-file", str(env_output), "-f", str(base_compose)]
    missing_files: list[str] = []
    if not base_compose.is_file():
        missing_files.append(str(base_compose))
    for ov_rel in plan.get("overlay_files", []):
        ov_path = repo_root / ov_rel
        if not ov_path.is_file():
            missing_files.append(str(ov_path))
        cmd.extend(["-f", str(ov_path)])
    for prof in plan.get("profiles", []):
        cmd.extend(["--profile", str(prof)])
    return cmd, missing_files


def check_start_readiness(
    plan: dict[str, Any],
    *,
    env_output: Path,
    repo_root: Path = REPO_ROOT,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
) -> dict[str, Any]:
    """Verify prerequisites before starting the selected stack (never returns secret values)."""
    blockers: list[str] = []
    warnings: list[str] = []
    profiles = set(plan.get("profiles", []))
    prefix_cmd, missing_compose = _compose_prefix_args(plan, env_output=env_output, repo_root=repo_root)
    up_cmd = [*prefix_cmd, "up", "-d"]
    display_cmd = " ".join(up_cmd)

    if env_output.is_symlink() or not env_output.is_file():
        blockers.append(f"Environment file missing or symlink: {env_output}")
        env_map: dict[str, str] = {}
    else:
        env_map = _parse_env_file_map(env_output)

    for mf in missing_compose:
        blockers.append(f"Missing Compose file: {mf}")

    # Required local secret presence (values are NEVER returned, logged, or printed)
    for prof, req_keys in _REQUIRED_SECRETS_BY_PROFILE.items():
        if prof in profiles:
            for key in req_keys:
                if not env_map.get(key, "").strip():
                    blockers.append(f"Profile '{prof}' requires non-empty local setting '{key}' in {env_output}.")

    if "proxy" in profiles:
        cfg_dir = env_map.get("CONFIG_DIR", "./runtime/config").strip() or "./runtime/config"
        caddyfile = Path(cfg_dir) / "caddy" / "Caddyfile"
        if not caddyfile.is_absolute():
            caddyfile = repo_root / caddyfile
        if not caddyfile.is_file():
            blockers.append(f"Profile 'proxy' requires Caddyfile at {caddyfile} (copy from templates/caddy/Caddyfile.example).")

    if "quality-profiles" in profiles:
        rec_key = env_map.get("RECYCLARR_API_KEY", "").strip()
        rec_key_file = env_map.get("RECYCLARR_API_KEY_FILE", "").strip()
        if not rec_key and not rec_key_file:
            blockers.append(
                f"Profile 'quality-profiles' requires non-empty local setting 'RECYCLARR_API_KEY' (>=32 chars, e.g. openssl rand -hex 32) or 'RECYCLARR_API_KEY_FILE' in {env_output}."
            )
        elif rec_key and not rec_key_file and len(rec_key) < 32:
            blockers.append(
                "Profile 'quality-profiles' setting 'RECYCLARR_API_KEY' must be at least 32 characters (value withheld; generate locally with openssl rand -hex 32)."
            )
        cfg_dir = env_map.get("CONFIG_DIR", "./runtime/config").strip() or "./runtime/config"
        rec_cfg = Path(cfg_dir) / "recyclarr" / "recyclarr.yml"
        if not rec_cfg.is_absolute():
            rec_cfg = repo_root / rec_cfg
        if not rec_cfg.is_file():
            warnings.append(f"Profile 'quality-profiles' has no {rec_cfg} yet (configure it and restart recyclarr before syncing).")

    if "automation" in profiles and not any(env_map.get(k, "").strip() for k in _AUTOMATION_KEY_NAMES):
        warnings.append("Profile 'automation' has no service API keys set yet; media-sync stays safe/idle until configured locally.")

    if ("monitoring" in profiles or "updates" in profiles or "autoheal" in profiles) and not env_map.get("DOCKER_GID", "").strip():
        warnings.append("DOCKER_GID is empty; socket-proxy and autoheal fall back to 65534:65534 and may not access /var/run/docker.sock.")

    # Validate host ports and detect duplicate host-port assignments strictly across active services (.env only)
    active_port_keys = active_host_port_keys(profiles)
    resolved_host_ports: dict[str, int] = {}
    for pk in sorted(active_port_keys):
        env_key, default_port = HOST_PORT_ENV_SPECS[pk]
        raw_p = str(env_map.get(env_key) or "").strip()
        if not raw_p:
            resolved_host_ports[pk] = default_port
            continue
        try:
            resolved_host_ports[pk] = parse_validated_port(raw_p, env_key)
        except ValueError as exc:
            blockers.append(str(exc))
    blockers.extend(
        find_host_port_conflicts(
            resolved_host_ports,
            active_services=active_port_keys,
        )
    )

    # Nested mountpoint check (always required because /data is mounted read-only in core Jellyfin)
    data_root_raw = env_map.get("DATA_ROOT", "./runtime/data").strip() or "./runtime/data"
    media_dir_raw = env_map.get("MEDIA_DIR", "./runtime/media").strip() or "./runtime/media"
    data_root = Path(data_root_raw) if Path(data_root_raw).is_absolute() else (repo_root / data_root_raw)
    media_dir = Path(media_dir_raw) if Path(media_dir_raw).is_absolute() else (repo_root / media_dir_raw)
    nested_mp = data_root / "media"
    if not nested_mp.is_dir() or nested_mp.is_symlink():
        blockers.append(
            f"Missing nested mountpoint directory: {nested_mp} (required because /data is mounted read-only; create it or run `./scripts/setup_host.sh --apply`)."
        )

    # Mount canary and optional separate-device guard (mirrors require_mount_entrypoint.sh)
    mg_enabled = env_map.get("MOUNT_GUARD_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
    if mg_enabled:
        canary_name = env_map.get("MOUNT_GUARD_CANARY_NAME", ".mount_ok").strip() or ".mount_ok"
        if not (data_root / canary_name).is_file():
            blockers.append(f"Missing mount canary in DATA_ROOT: {data_root / canary_name}")
        if not (media_dir / canary_name).is_file():
            blockers.append(f"Missing mount canary in MEDIA_DIR: {media_dir / canary_name}")
        req_sep = env_map.get("MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE", "true").strip().lower() not in ("0", "false", "no", "off")
        if req_sep:
            sep, sep_reason = setup_wizard.detect_storage_separation(str(data_root), str(media_dir))
            if sep is not True:
                blockers.append(
                    f"MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true requires distinct devices ({sep_reason})."
                )

    docker_ok = bool(which("docker"))
    if not docker_ok:
        blockers.append("Docker CLI ('docker') not found on PATH.")
    else:
        try:
            cp_info = runner(
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            if cp_info.returncode != 0:
                blockers.append("Docker daemon is not reachable (check service status and user permissions).")
        except (OSError, subprocess.SubprocessError) as exc:
            blockers.append(f"Docker daemon check failed: {sanitize_text(type(exc).__name__)}")

        try:
            cp_ver = runner(
                ["docker", "compose", "version"],
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            if cp_ver.returncode != 0:
                blockers.append("Docker Compose plugin ('docker compose') is not available.")
        except (OSError, subprocess.SubprocessError) as exc:
            blockers.append(f"Docker Compose check failed: {sanitize_text(type(exc).__name__)}")

        if not missing_compose and not (env_output.is_symlink() or not env_output.is_file()):
            try:
                cp_cfg = runner(
                    [*prefix_cmd, "config", "--quiet"],
                    text=True,
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                if cp_cfg.returncode != 0:
                    diag = classify_subprocess_failure(cp_cfg.stderr, cp_cfg.stdout, returncode=cp_cfg.returncode)
                    blockers.append(f"Generated Compose configuration failed validation: {diag}")
                else:
                    blockers.extend(
                        _detect_compose_name_collisions(
                            plan=plan,
                            env_map=env_map,
                            repo_root=repo_root,
                            runner=runner,
                        )
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                blockers.append(f"Compose validation failed: {sanitize_text(type(exc).__name__)}")

        # Early read-only warning for rootless Docker user-namespace UID mapping
        rl = detect_docker_rootless(runner=runner, which=which)
        if rl["rootless"]:
            rng_txt = (
                f" (subuid range {rl['subuid_start']}..{rl['subuid_start'] + rl['subuid_count'] - 1})"
                if rl["subuid_start"] is not None and rl["subuid_count"] is not None
                else ""
            )
            puid_raw = env_map.get("PUID", "1000").strip() or "1000"
            if puid_raw != "0":
                warnings.append(
                    f"Rootless Docker detected{rng_txt} with PUID={puid_raw}: container UIDs map into subuids on the host "
                    "(key discovery stays fail-closed on subuid-owned files, and host-owned /data/media dirs appear as 0:0 inside containers). "
                    "See FIRST_RUN.md (Rootless Docker Notes) — enter API keys manually in 0600 .env and never use chmod 777."
                )

    return {
        "ready": len(blockers) == 0,
        "blockers": blockers,
        "warnings": warnings,
        "compose_command": up_cmd,
        "compose_command_display": display_cmd,
        "manual_next_steps": list(plan.get("manual_next_steps", [])),
    }


def start_stack(
    plan: dict[str, Any],
    *,
    env_output: Path,
    repo_root: Path = REPO_ROOT,
    dry_run: bool = True,
    start_requested: bool = False,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
) -> dict[str, Any]:
    """Start ONLY the selected Compose profiles/overlays after explicit opt-in and readiness checks."""
    if dry_run:
        return {
            "started": False,
            "skipped": True,
            "reason": "dry_run",
            "readiness": None,
            "error": "",
            "manual_next_steps": list(plan.get("manual_next_steps", [])),
        }
    if not start_requested:
        return {
            "started": False,
            "skipped": True,
            "reason": "not_requested",
            "readiness": None,
            "error": "",
            "manual_next_steps": list(plan.get("manual_next_steps", [])),
        }

    readiness = check_start_readiness(
        plan,
        env_output=env_output,
        repo_root=repo_root,
        runner=runner,
        which=which,
    )
    if not readiness["ready"]:
        return {
            "started": False,
            "skipped": False,
            "reason": "prerequisites_not_met",
            "readiness": readiness,
            "error": "Start prerequisites not met; no containers were started.",
            "manual_next_steps": readiness["manual_next_steps"],
        }

    try:
        cp = runner(
            readiness["compose_command"],
            text=True,
            capture_output=True,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "started": False,
            "skipped": False,
            "reason": "start_exception",
            "readiness": readiness,
            "exit_code": None,
            "error": f"Failed to start stack: {sanitize_text(type(exc).__name__)}",
            "manual_next_steps": readiness["manual_next_steps"],
        }

    if cp.returncode != 0:
        rc_clean = _clean_exit_code(cp.returncode)
        rc_txt = str(rc_clean) if rc_clean is not None else "unknown"
        diag = classify_subprocess_failure(cp.stderr, cp.stdout)
        return {
            "started": False,
            "skipped": False,
            "reason": "compose_up_failed",
            "readiness": readiness,
            "exit_code": rc_clean,
            "error": f"docker compose up failed (exit {rc_txt}): {diag}",
            "manual_next_steps": readiness["manual_next_steps"],
        }

    return {
        "started": True,
        "skipped": False,
        "reason": "started",
        "readiness": readiness,
        "exit_code": 0,
        "compose_command_display": readiness["compose_command_display"],
        "error": "",
        "manual_next_steps": readiness["manual_next_steps"],
    }
