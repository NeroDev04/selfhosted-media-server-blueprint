"""Strictly read-only diagnostic doctor for Self-Hosted Media Server Blueprint.

Reuses existing modules without duplicating logic:
  - ``scripts/toolkit/installer_core.py`` (prerequisites, recovery journal,
    ``check_start_readiness()``, Compose argv helper, secret-key registry)
  - ``scripts/healthcheck.py`` (disk/RAM headroom, mount guard, Jellyfin ``/health``)
  - ``scripts/toolkit/http_client.py`` (secret-sanitized local HTTP GET probes)

Guarantees:
  - Zero filesystem mutations (no lock/recovery/env/state writes).
  - Zero container start/stop/restart/update/prune calls.
  - Zero secret values printed or returned (presence flags only).
  - Fixed argv subprocess calls only; HTTP probes strictly limited to known
    local Blueprint service ports on loopback (127.0.0.1 / ::1).
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

import healthcheck
from toolkit import installer_core as ic
from toolkit.scan_guard import summarize_scan_guard_for_doctor
from toolkit.sync_first_import_scan import summarize_first_import_scan_for_doctor
from toolkit.sync_clients import summarize_library_realtime_monitoring
from toolkit.http_client import HttpClient, sanitize_text

# Services defined with ``restart: "no"`` in docker-compose.yml.
ALLOWED_ONESHOT_SERVICES: frozenset[str] = frozenset({"recyclarr"})

# Conservative minimum memory limit for Recyclarr v9 server + concurrent `exec recyclarr sync --preview`.
# Measured cgroup peak during live preview -> sync -> repeat preview was ~272 MiB (incl. page cache);
# the legacy 128m default triggers cgroup OOMKilled (Exit 137).
RECYCLARR_RECOMMENDED_MIN_MEM_MIB = 384
_MEM_LIMIT_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(b|k|kb|kib|m|mb|mib|g|gb|gib|t|tb|tib)?\s*$",
    re.IGNORECASE,
)


def _parse_mem_limit_mib(raw: str) -> float | None:
    """Parse a Docker memory size string into MiB (binary units), returning None if invalid."""
    if not isinstance(raw, str):
        return None
    m = _MEM_LIMIT_RE.match(raw)
    if not m:
        return None
    try:
        value = float(m.group(1))
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    unit = (m.group(2) or "b").lower()
    if unit == "b":
        mib = value / (1024.0 * 1024.0)
    elif unit in ("k", "kb", "kib"):
        mib = value / 1024.0
    elif unit in ("m", "mb", "mib"):
        mib = value
    elif unit in ("g", "gb", "gib"):
        mib = value * 1024.0
    else:
        mib = value * 1024.0 * 1024.0
    return mib if math.isfinite(mib) else None

# Known local HTTP probe specifications: (env_port_key, default_port, path, expect_kind).
# ``expect_kind`` validates response semantics strictly instead of treating any HTTP 200 as healthy:
#   - "json": HTTP 200 + valid JSON object (no HTML error/login pages, no status="error")
#   - "text_health": HTTP 200 + plain text containing "healthy" or "ok" (not HTML)
#   - "empty_or_text": HTTP 200 + empty or non-HTML text body (for /healthcheck endpoints)
# Only probed when BIND_ADDRESS is loopback and the service is reported running.
LOCAL_HTTP_PROBES: dict[str, tuple[str, int, str, str]] = {
    "jellyfin": ("JELLYFIN_PORT", 8096, "/health", "text_health"),
    "radarr": ("RADARR_PORT", 7878, "/ping", "json"),
    "sonarr": ("SONARR_PORT", 8989, "/ping", "json"),
    "prowlarr": ("PROWLARR_PORT", 9696, "/ping", "json"),
    "bazarr": ("BAZARR_PORT", 6767, "/api/system/ping", "json"),
    "sabnzbd": ("SABNZBD_PORT", 8080, "/api?mode=version&output=json", "json"),
    "seerr": ("SEERR_PORT", 5055, "/api/v1/status", "json"),
    "maintainerr": ("MAINTAINERR_PORT", 6246, "/api/app/status", "json"),
    "beszel": ("BESZEL_PORT", 8090, "/api/health", "json"),
    "dozzle": ("DOZZLE_PORT", 8888, "/healthcheck", "empty_or_text"),
}


def _evaluate_probe_response(status: int | None, ctype: str, body: str, err: str | None, expect: str) -> tuple[bool, str]:
    if err is not None:
        return False, sanitize_text(err)
    if status != 200:
        return False, f"HTTP {status}"
    trimmed = (body or "").strip()
    low = trimmed.lower()
    is_html = "html" in ctype or low.startswith("<!doctype") or low.startswith("<html")
    if expect == "json":
        if is_html:
            return False, "unexpected HTML response (expected JSON)"
        try:
            parsed = json.loads(trimmed)
        except json.JSONDecodeError:
            return False, "invalid JSON response"
        if not isinstance(parsed, dict):
            return False, "unexpected JSON type (expected object)"
        if "code" in parsed and isinstance(parsed["code"], int) and parsed["code"] >= 400:
            return False, f"JSON status code {parsed['code']}"
        if isinstance(parsed.get("status"), str) and parsed["status"].strip().lower() in ("error", "fail", "unhealthy"):
            return False, f"service reported status={parsed['status']}"
        return True, "HTTP 200 (json)"
    if expect == "text_health":
        if is_html or not trimmed:
            return False, "unexpected empty/HTML health response"
        if "healthy" in low or low == "ok":
            return True, "HTTP 200 (text)"
        return False, "unexpected health response text"
    # empty_or_text
    if is_html:
        return False, "unexpected HTML response"
    return True, "HTTP 200 (ok)"

EXIT_HEALTHY = 0
EXIT_UNHEALTHY = 1
EXIT_INCOMPLETE = 2
EXIT_UNKNOWN = 3


def doctor_exit_code(report: dict[str, Any]) -> int:
    """Map canonical install_state to a deterministic CLI exit code."""
    st = str(report.get("install_state") or "unknown")
    if st == "healthy":
        return EXIT_HEALTHY
    if st == "incomplete":
        return EXIT_INCOMPLETE
    if st in ("unhealthy", "inconsistent"):
        return EXIT_UNHEALTHY
    return EXIT_UNKNOWN


def parse_compose_ps_json(stdout: str) -> list[dict[str, Any]]:
    """Parse ``docker compose ps --format json`` robustly (NDJSON or JSON array)."""
    text = (stdout or "").strip()
    if not text:
        return []
    rows: list[dict[str, Any]] = []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except json.JSONDecodeError:
            pass
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _expected_services(profiles: list[str], schema: dict[str, Any]) -> list[str]:
    """Return ordered unique service IDs expected for core + selected profiles."""
    profile_map = {p["id"]: list(p.get("services") or []) for p in schema.get("profiles", [])}
    seen: list[str] = ["jellyfin"]
    for prof in profiles:
        for svc in profile_map.get(prof, []):
            if svc not in seen:
                seen.append(svc)
    return seen


def _resolve_doctor_port(env_map: dict[str, str], port_key: str, default_port: int) -> tuple[int | None, str]:
    """Resolve port strictly from .env (no shell widening) using shared installer_core validation."""
    raw = str(env_map.get(port_key) or "").strip()
    if not raw:
        return default_port, ""
    try:
        return ic.parse_validated_port(raw, port_key), ""
    except ValueError as exc:
        return None, str(exc)


def _match_service_row(svc: str, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    for row in rows:
        rs = str(row.get("Service") or row.get("Name") or "").strip()
        if rs == svc or rs.endswith(f"-{svc}") or rs.endswith(f"_{svc}"):
            return row
    return None


def _row_exit_code(row: dict[str, Any]) -> int | None:
    raw = row.get("ExitCode")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
        return int(raw.strip())
    return None


def run_doctor(
    *,
    schema: dict[str, Any],
    env_example: Path,
    env_output: Path,
    state_output: Path,
    repo_root: Path = ic.REPO_ROOT,
    runner: Any = None,
    which: Any = None,
    http_client: HttpClient | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Run strictly read-only stack diagnostics and return canonical English JSON."""
    runner = runner if runner is not None else subprocess.run
    which = which if which is not None else shutil.which
    prereqs = ic.check_prerequisites()
    rec_info = ic.read_recovery_state(state_output)
    rec_data = rec_info["data"] if rec_info["exists"] and not rec_info["corrupt"] and not rec_info["symlink"] else None

    env_is_symlink = env_output.is_symlink()
    env_exists = env_output.is_file() and not env_is_symlink
    state_is_symlink = state_output.is_symlink()
    state_exists = state_output.is_file() and not state_is_symlink

    next_steps: list[str] = []
    issues: list[str] = []
    warnings: list[str] = []

    cfg: dict[str, Any] | None = None
    state_corrupt = False
    state_error = ""
    if state_exists:
        try:
            cfg = ic.load_config_file(state_output, schema)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            state_corrupt = True
            state_error = f"Installer state unreadable or invalid: {sanitize_text(type(exc).__name__)}"

    env_map = ic._parse_env_file_map(env_output) if env_exists else {}

    # Determine install_state honestly before probing containers
    install_state = "healthy"
    recovery_summary: dict[str, Any] = {
        "exists": bool(rec_info["exists"]),
        "corrupt": bool(rec_info["corrupt"]),
        "symlink": bool(rec_info["symlink"]),
        "install_in_progress": bool(rec_data.get("install_in_progress")) if rec_data else False,
        "phase": str(rec_data.get("phase") or "") if rec_data else "",
        "completed_steps": list(rec_data.get("completed_steps") or []) if rec_data else [],
        "plan_sha256": str(rec_data.get("plan_sha256") or "") if rec_data else "",
        "error": str(rec_info["error"] or (rec_data.get("error") if rec_data else "") or ""),
    }

    if env_is_symlink or state_is_symlink or rec_info["symlink"]:
        install_state = "inconsistent"
        issues.append("Symlink detected for .env, state file, or recovery journal (refused for safety).")
        next_steps.append("Inspect file paths with `ls -la` and replace symlinks with regular 0600 files.")
    elif rec_info["corrupt"] or state_corrupt:
        install_state = "inconsistent"
        if rec_info["corrupt"]:
            issues.append(rec_info["error"])
        if state_corrupt:
            issues.append(state_error)
        next_steps.append("Back up existing files before inspecting/rebuilding state with `python3 scripts/install.py --plan`.")
    elif rec_data and rec_data.get("install_in_progress"):
        install_state = "incomplete"
        phase = recovery_summary["phase"] or "unknown"
        issues.append(f"Previous apply did not finish cleanly (phase={phase}).")
        next_steps.append(
            f"Resume explicitly after review: python3 scripts/install.py --resume --apply --env-output {env_output} --state-file {state_output}"
        )
    elif not env_exists and not state_exists and not rec_info["exists"]:
        install_state = "not_installed"
        next_steps.append("Preview installation with `python3 scripts/install.py --plan`.")
    elif (rec_data and not rec_data.get("install_in_progress")) and (not env_exists or not state_exists):
        install_state = "inconsistent"
        issues.append("Recovery journal reports completed install, but .env or state file is missing.")
        next_steps.append("Review backups or re-run `python3 scripts/install.py --plan` to reconstruct missing files.")

    # Build canonical plan from state (or safe defaults if state missing)
    active_cfg = cfg if cfg is not None else ic.default_config(schema)
    plan = ic.build_plan(
        active_cfg,
        schema,
        env_example=env_example,
        env_output=env_output,
        state_output=state_output,
        host_info=prereqs["host"],
        dry_run=True,
    )
    prefix_cmd, _missing_compose = ic._compose_prefix_args(plan, env_output=env_output, repo_root=repo_root)

    # Secret presence flags ONLY (values are NEVER stored, printed, or returned)
    secret_presence: dict[str, str] = {}
    selected_profiles = set(plan.get("profiles", []))
    for prof, keys in ic._REQUIRED_SECRETS_BY_PROFILE.items():
        if prof in selected_profiles:
            for key in keys:
                secret_presence[key] = "present" if env_map.get(key, "").strip() else "missing"
    if "quality-profiles" in selected_profiles:
        has_rec_key = bool(env_map.get("RECYCLARR_API_KEY", "").strip() or env_map.get("RECYCLARR_API_KEY_FILE", "").strip())
        secret_presence["RECYCLARR_API_KEY"] = "present" if has_rec_key else "missing"
        raw_rec_mem = env_map.get("RECYCLARR_MEM_LIMIT", "").strip()
        if env_exists and raw_rec_mem:
            rec_mib = _parse_mem_limit_mib(raw_rec_mem)
            if rec_mib is not None and 0 < rec_mib < RECYCLARR_RECOMMENDED_MIN_MEM_MIB:
                warnings.append(
                    f"RECYCLARR_MEM_LIMIT is set to {raw_rec_mem} (recommended: >=384m). "
                    "Legacy 128m limits can trigger cgroup OOMKilled (Exit 137) when running "
                    "'docker exec recyclarr recyclarr sync --preview' alongside the Recyclarr v9 server; "
                    "update .env manually (never auto-changed)."
                )
    if "automation" in selected_profiles:
        for key in ic._AUTOMATION_KEY_NAMES:
            secret_presence[key] = "present" if env_map.get(key, "").strip() else "missing"

    # Reuse readiness check (skips port-free checks so running own services never trigger false conflicts!)
    readiness: dict[str, Any] | None = None
    if install_state not in ("not_installed",):
        readiness = ic.check_start_readiness(
            plan,
            env_output=env_output,
            repo_root=repo_root,
            runner=runner,
            which=which,
        )
        for w in readiness.get("warnings", []):
            warnings.append(w)

    # Reuse healthcheck.py for host disk/RAM + mount guard + local Jellyfin /health (no arbitrary URLs)
    bind_raw = (env_map.get("BIND_ADDRESS") or active_cfg["base"].get("bind_address") or "127.0.0.1").strip()
    is_loopback = bind_raw in ("127.0.0.1", "::1", "localhost")
    probe_host = f"[{bind_raw}]" if ":" in bind_raw else ("127.0.0.1" if bind_raw == "localhost" else bind_raw)

    data_dir_raw = (env_map.get("DATA_ROOT") or active_cfg["base"].get("data_root") or "").strip()
    media_dir_raw = (env_map.get("MEDIA_DIR") or active_cfg["base"].get("media_dir") or "").strip()
    data_dir = str((Path(data_dir_raw) if Path(data_dir_raw).is_absolute() else repo_root / data_dir_raw)) if data_dir_raw else ""
    media_dir = str((Path(media_dir_raw) if Path(media_dir_raw).is_absolute() else repo_root / media_dir_raw)) if media_dir_raw else ""
    mg_enabled = env_map.get("MOUNT_GUARD_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
    req_sep = env_map.get("MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE", "true").strip().lower() not in ("0", "false", "no", "off")
    canary_name = env_map.get("MOUNT_GUARD_CANARY_NAME", ".mount_ok").strip() or ".mount_ok"

    # Read-only rootless Docker media-folder ownership check (never chowns or modifies files)
    if install_state != "not_installed" and media_dir:
        rl = ic.detect_docker_rootless(runner=runner, which=which)
        puid_raw = env_map.get("PUID", "1000").strip() or "1000"
        if rl["rootless"] and puid_raw != "0":
            host_uid = os.geteuid()
            for sub in ("movies", "tv"):
                sub_p = Path(media_dir) / sub
                if sub_p.is_dir() and not sub_p.is_symlink():
                    try:
                        st_dir = sub_p.stat()
                        if st_dir.st_uid == host_uid and not (st_dir.st_mode & 0o002):
                            warnings.append(
                                f"Rootless Docker with PUID={puid_raw}: {sub_p} is owned by host uid={host_uid} (mode {oct(st_dir.st_mode & 0o777)}), "
                                "which appears as 0:0 inside the container and may be unwritable to Radarr/Sonarr. "
                                "See FIRST_RUN.md (Rootless Docker Notes); never use chmod 777."
                            )
                            break
                    except OSError:
                        pass

    # Compose ps scoped strictly to THIS project's compose file, overlays, profiles, and env file
    services_report: list[dict[str, Any]] = []
    compose_ps_ok = False
    compose_ps_error = ""
    if install_state not in ("not_installed", "inconsistent", "incomplete") and readiness is not None:
        docker_ok = bool(which("docker"))
        if not docker_ok or any("Docker daemon is not reachable" in b or "Docker Compose plugin" in b for b in readiness["blockers"]):
            compose_ps_error = "Docker daemon or Compose plugin unavailable; container status unknown."
        else:
            try:
                cp_ps = runner(
                    [*prefix_cmd, "ps", "--all", "--format", "json"],
                    text=True,
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
                if cp_ps.returncode == 0:
                    compose_ps_ok = True
                    rows = parse_compose_ps_json(cp_ps.stdout)
                else:
                    rows = []
                    rc_clean = ic._clean_exit_code(cp_ps.returncode)
                    rc_txt = str(rc_clean) if rc_clean is not None else "unknown"
                    diag = ic.classify_subprocess_failure(cp_ps.stderr, cp_ps.stdout)
                    compose_ps_error = f"docker compose ps failed (exit {rc_txt}): {diag}"
            except (OSError, subprocess.SubprocessError) as exc:
                rows = []
                compose_ps_error = f"docker compose ps error: {sanitize_text(type(exc).__name__)}"

            if compose_ps_ok:
                expected = _expected_services(list(plan.get("profiles", [])), schema)
                for svc in expected:
                    oneshot = svc in ALLOWED_ONESHOT_SERVICES
                    row = _match_service_row(svc, rows)
                    if row is None:
                        status = "warn" if oneshot else "fail"
                        services_report.append({
                            "service": svc,
                            "oneshot": oneshot,
                            "state": "missing",
                            "health": "",
                            "exit_code": None,
                            "status": status,
                            "hint": f"Start selected stack: {' '.join([*prefix_cmd, 'up', '-d', svc])}",
                        })
                        if oneshot:
                            warnings.append(f"Optional one-shot service '{svc}' has not run yet.")
                        else:
                            issues.append(f"Required service '{svc}' container is missing.")
                        continue

                    c_state = str(row.get("State") or "unknown").strip().lower()
                    c_health = str(row.get("Health") or "").strip().lower()
                    exit_code = _row_exit_code(row)
                    if oneshot:
                        if c_state == "running":
                            st, hint = "ok", ""
                        elif c_state == "exited" and exit_code == 0:
                            st, hint = "ok", "one-shot completed cleanly"
                        else:
                            st = "warn"
                            hint = f"Inspect one-shot logs: {' '.join([*prefix_cmd, 'logs', svc])}"
                            warnings.append(f"One-shot service '{svc}' exited with state={c_state} code={exit_code}.")
                    else:
                        if c_state == "running" and c_health in ("", "healthy"):
                            st, hint = "ok", ""
                        elif c_state == "running" and c_health == "starting":
                            st = "warn"
                            hint = f"Service '{svc}' is still starting; re-run doctor shortly."
                            warnings.append(hint)
                        else:
                            st = "fail"
                            hint = f"Inspect logs: {' '.join([*prefix_cmd, 'logs', svc])}"
                            issues.append(f"Required service '{svc}' is {c_state}" + (f" (health={c_health})" if c_health else "") + ".")
                    services_report.append({
                        "service": svc,
                        "oneshot": oneshot,
                        "state": c_state,
                        "health": c_health,
                        "exit_code": exit_code,
                        "status": st,
                        "hint": hint,
                    })

    # Local-only HTTP checks for running known services (never arbitrary external URLs)
    http_checks: list[dict[str, Any]] = []
    running_svcs = {s["service"] for s in services_report if s["state"] == "running"}
    # Validate active host ports and detect duplicate assignments strictly from .env (no shell widening)
    conflicting_ports: set[int] = set()
    active_port_keys = ic.active_host_port_keys(selected_profiles, schema)
    doctor_port_map: dict[str, int] = {}
    for pk in sorted(active_port_keys):
        env_key, def_p = ic.HOST_PORT_ENV_SPECS[pk]
        p_val, p_err = _resolve_doctor_port(env_map, env_key, def_p)
        if p_val is not None and not p_err:
            doctor_port_map[pk] = p_val
    port_counts: dict[int, int] = {}
    for _p in doctor_port_map.values():
        port_counts[_p] = port_counts.get(_p, 0) + 1
    for _p, _cnt in port_counts.items():
        if _cnt > 1:
            conflicting_ports.add(_p)
    for _conflict_msg in ic.find_host_port_conflicts(doctor_port_map, active_services=active_port_keys):
        if _conflict_msg not in issues:
            issues.append(_conflict_msg)

    jf_url = ""
    if is_loopback and "jellyfin" in running_svcs:
        jf_port, jf_port_err = _resolve_doctor_port(env_map, "JELLYFIN_PORT", 8096)
        if jf_port_err:
            issues.append(f"Invalid port configuration for jellyfin: {jf_port_err}")
        elif jf_port not in conflicting_ports:
            jf_url = f"http://{probe_host}:{jf_port}"

    hc_result = healthcheck.run_healthcheck(
        data_dir=data_dir if (install_state != "not_installed" and mg_enabled) else "",
        media_dir=media_dir if (install_state != "not_installed" and mg_enabled) else "",
        canary_name=canary_name,
        require_separate_device=req_sep,
        jellyfin_url=jf_url if http_client is None else "",
        timeout=timeout,
    )
    if http_client is not None and jf_url:
        st, _, err = http_client.request("GET", f"{jf_url}/health", timeout=timeout, max_retries=0)
        http_checks.append({
            "service": "jellyfin",
            "url": f"{jf_url}/health",
            "status": "ok" if (st == 200 and err is None) else "fail",
            "detail": f"HTTP {st}" if err is None else sanitize_text(err),
        })
        if not (st == 200 and err is None):
            issues.append(f"Local HTTP health check failed for jellyfin ({jf_url}/health).")
    elif jf_url:
        for item in hc_result.get("checks", []):
            if item.get("name") == "jellyfin_health":
                ok = item.get("status") == "ok"
                http_checks.append({
                    "service": "jellyfin",
                    "url": f"{jf_url}/health",
                    "status": "ok" if ok else "fail",
                    "detail": str(item.get("detail", "")),
                })
                if not ok:
                    issues.append(f"Local HTTP health check failed for jellyfin ({jf_url}/health).")

    client = http_client or HttpClient(user_agent="mediaserver-doctor/1.0")
    if is_loopback:
        for svc, (port_key, def_port, path, expect) in LOCAL_HTTP_PROBES.items():
            if svc == "jellyfin" or svc not in running_svcs:
                continue
            port, port_err = _resolve_doctor_port(env_map, port_key, def_port)
            if port_err:
                issues.append(f"Invalid port configuration for {svc}: {port_err}")
                continue
            if port in conflicting_ports:
                continue
            url = f"http://{probe_host}:{port}{path}"
            if hasattr(client, "request_raw"):
                st, ctype, raw_body, err = client.request_raw("GET", url, timeout=timeout, allow_redirects=False, disable_proxy=True)
                passed, detail = _evaluate_probe_response(st, ctype, raw_body, err, expect)
            else:
                # Backward compatibility for minimal fake HTTP clients in unit tests
                st, body_obj, err = client.request("GET", url, timeout=timeout, max_retries=0)
                if expect == "json":
                    passed = err is None and st == 200 and isinstance(body_obj, dict)
                else:
                    passed = err is None and st == 200
                detail = f"HTTP {st}" if err is None else sanitize_text(err)
            http_checks.append({
                "service": svc,
                "url": url,
                "status": "ok" if passed else "fail",
                "detail": detail,
            })
            if not passed:
                issues.append(f"Local HTTP check failed for {svc} ({url}: {detail}).")
    elif running_svcs:
        warnings.append(f"HTTP probes skipped because BIND_ADDRESS={bind_raw!r} is non-loopback.")

    # Read-only Jellyfin library real-time monitoring inspection (zero mutations, no token echo)
    jellyfin_libraries: dict[str, Any] = {
        "status": "skipped",
        "libraries": [],
        "disabled_count": 0,
        "unknown_count": 0,
        "missing_movie_library": None,
        "missing_tv_library": None,
    }
    jf_key = str(env_map.get("JELLYFIN_API_KEY") or "").strip()
    if is_loopback and "jellyfin" in running_svcs and jf_url:
        if not jf_key:
            jellyfin_libraries["status"] = "skipped_no_key"
        else:
            vf_url = f"{jf_url}/Library/VirtualFolders"
            jf_hdr = {"Authorization": f'MediaBrowser Token="{jf_key}"'}
            vf_data: Any = None
            vf_ok = False
            vf_detail = ""
            if hasattr(client, "request_raw"):
                st_vf, _ct_vf, raw_vf, err_vf = client.request_raw(
                    "GET", vf_url, headers=jf_hdr, timeout=timeout, allow_redirects=False, disable_proxy=True
                )
                if err_vf is None and st_vf == 200:
                    try:
                        parsed_vf = json.loads((raw_vf or "").strip())
                        if isinstance(parsed_vf, list):
                            vf_data = parsed_vf
                            vf_ok = True
                        else:
                            vf_detail = "unexpected JSON type (expected list)"
                    except json.JSONDecodeError:
                        vf_detail = "invalid JSON response"
                else:
                    vf_detail = sanitize_text(err_vf) if err_vf is not None else f"HTTP {st_vf}"
            else:
                st_vf, body_vf, err_vf = client.request(
                    "GET", vf_url, headers=jf_hdr, timeout=timeout, max_retries=0
                )
                if err_vf is None and st_vf == 200 and isinstance(body_vf, list):
                    vf_data = body_vf
                    vf_ok = True
                else:
                    vf_detail = sanitize_text(err_vf) if err_vf is not None else f"HTTP {st_vf}"
            if vf_ok:
                jellyfin_libraries = summarize_library_realtime_monitoring(vf_data)
                if jellyfin_libraries["status"] == "missing":
                    warnings.append("No Jellyfin movies or tvshows library found yet; enable Real-time monitoring when creating local libraries (NFS/SMB: use manual scan or 12h fallback).")
                else:
                    if jellyfin_libraries.get("missing_movie_library"):
                        warnings.append("No Jellyfin movies library found yet; enable Real-time monitoring when creating local libraries (NFS/SMB: use manual scan or 12h fallback).")
                    if jellyfin_libraries.get("missing_tv_library"):
                        warnings.append("No Jellyfin tvshows library found yet; enable Real-time monitoring when creating local libraries (NFS/SMB: use manual scan or 12h fallback).")
                for lib in jellyfin_libraries["libraries"]:
                    if lib["relevant"] and lib["enable_realtime_monitor"] is False:
                        warnings.append(
                            f"Jellyfin library '{lib['name']}' ({lib['collection_type']}) has EnableRealtimeMonitor=false — new imports stay hidden until the 12h scan (even Media/Updated 204). Enable for local drives; on NFS/SMB keep manual/12h fallback."
                        )
                    elif lib["relevant"] and lib["enable_realtime_monitor"] is None:
                        warnings.append(
                            f"Jellyfin library '{lib['name']}' ({lib['collection_type']}) did not report EnableRealtimeMonitor status."
                        )
            else:
                jellyfin_libraries["status"] = "unavailable"
                warnings.append(
                    f"Unable to read Jellyfin libraries via GET /Library/VirtualFolders ({vf_detail}); ensure Jellyfin uses Authorization: MediaBrowser Token authentication."
                )

    # Read-only inspection of persisted media-sync scan_guard & first_import_scan state (no secrets, symlink-safe)
    scan_guard_summary: dict[str, Any] = {
        "active": False,
        "status": "inactive",
        "consecutive_stable": 0,
        "required_stable_cycles": 0,
        "jellyfin_refresh_paused": False,
        "manual_confirm_required": False,
        "last_errors": [],
    }
    first_import_scan_summary: dict[str, Any] = {
        "status": "inactive",
        "pending_count": 0,
        "backoff_count": 0,
        "exhausted_count": 0,
        "verified_count": 0,
        "libraries": [],
    }
    ms_state_raw = (env_map.get("MEDIA_SYNC_STATE_FILE") or "").strip()
    if not ms_state_raw and data_dir:
        ms_state_raw = str(Path(data_dir) / "media_sync_state.json")
    if ms_state_raw:
        ms_path = Path(ms_state_raw)
        if not ms_path.is_absolute():
            ms_path = repo_root / ms_path
        if ms_path.is_file() and not ms_path.is_symlink():
            try:
                if ms_path.stat().st_size <= 5 * 1024 * 1024:
                    ms_obj = json.loads(ms_path.read_text(encoding="utf-8"))
                    if isinstance(ms_obj, dict) and isinstance(ms_obj.get("scan_guard"), dict):
                        scan_guard_summary = summarize_scan_guard_for_doctor(ms_obj["scan_guard"])
                    if isinstance(ms_obj, dict) and isinstance(ms_obj.get("first_import_scan"), dict):
                        first_import_scan_summary = summarize_first_import_scan_for_doctor(ms_obj["first_import_scan"])
            except (OSError, json.JSONDecodeError, ValueError):
                warnings.append("Unable to read media-sync scan_guard state (check permissions/JSON).")
    if first_import_scan_summary["status"] == "exhausted":
        warnings.append(
            "Jellyfin first-import library scan exhausted retries on one or more empty libraries; inspect paths/permissions or run a manual scan."
        )
    elif first_import_scan_summary["status"] == "backoff":
        warnings.append(
            "Jellyfin first-import library scan is in retry backoff on one or more empty libraries."
        )
    if scan_guard_summary["status"] == "outage":
        issues.append("Storage-outage scan guard is ACTIVE (outage) — scans, refreshes, imports, and deletions are paused.")
        if install_state == "healthy":
            install_state = "unhealthy"
        next_steps.append("Verify storage mounts and canaries before waiting for stabilization cycles to complete.")
    elif scan_guard_summary["status"] == "manual_confirm_required":
        issues.append("Storage-outage scan guard requires MANUAL mount-identity confirmation (possible fallback FS or changed disk).")
        if install_state == "healthy":
            install_state = "unhealthy"
        next_steps.append("Inspect real mount identity and confirm via MEDIA_SYNC_SCAN_GUARD_CONFIRM_IDENTITY_HASH after verification.")
    elif scan_guard_summary["status"] == "stabilizing":
        warnings.append(
            f"Storage-outage scan guard is stabilizing ({scan_guard_summary['consecutive_stable']}/{scan_guard_summary['required_stable_cycles']} healthy checks)."
        )

    # Aggregate final install_state when installed cleanly
    if install_state == "healthy":
        if readiness is not None and not readiness["ready"]:
            # If Docker/Compose unreachable AND no hard file/secret/mount blocker, report unknown
            non_docker_blockers = [
                b for b in readiness["blockers"]
                if "Docker CLI" not in b and "Docker daemon" not in b and "Docker Compose plugin" not in b
            ]
            for b in non_docker_blockers:
                if b not in issues:
                    issues.append(b)
            if non_docker_blockers:
                install_state = "unhealthy"
                if compose_ps_error and compose_ps_error not in warnings:
                    warnings.append(compose_ps_error)
            elif compose_ps_error:
                install_state = "unknown"
                warnings.append(compose_ps_error)
        elif compose_ps_error:
            install_state = "unknown"
            warnings.append(compose_ps_error)

        if any(s["status"] == "fail" for s in services_report) or any(h["status"] == "fail" for h in http_checks):
            install_state = "unhealthy"
        elif any(item.get("name") in ("mount_guard", "disk_root", "memory") and item.get("status") == "fail" for item in hc_result.get("checks", [])):
            if install_state != "unknown":
                install_state = "unhealthy"
            for item in hc_result.get("checks", []):
                if item.get("name") in ("mount_guard", "disk_root", "memory") and item.get("status") == "fail":
                    msg = f"{item['name']}: {item['detail']}"
                    if msg not in issues:
                        issues.append(msg)

    if install_state == "healthy" and not next_steps:
        next_steps.append("Stack looks healthy. No action required.")
    elif install_state == "unknown" and not next_steps:
        next_steps.append("Start or grant access to the Docker daemon, then re-run `python3 scripts/install.py --doctor`.")
    elif install_state == "unhealthy" and not next_steps:
        for s in services_report:
            if s["status"] == "fail" and s["hint"]:
                next_steps.append(s["hint"])
        if not next_steps:
            next_steps.append("Review the blockers above, then re-run `python3 scripts/install.py --doctor`.")

    report: dict[str, Any] = {
        "read_only": True,
        "schema_version": schema["schema_version"],
        "install_state": install_state,
        "env_exists": env_exists,
        "state_exists": state_exists,
        "profiles": list(plan.get("profiles", [])),
        "overlays": list(plan.get("overlays", [])),
        "compose_command_display": " ".join(prefix_cmd),
        "recovery": recovery_summary,
        "scan_guard": scan_guard_summary,
        "first_import_scan": first_import_scan_summary,
        "jellyfin_libraries": jellyfin_libraries,
        "prerequisites": prereqs,
        "healthcheck": hc_result,
        "secret_presence": secret_presence,
        "readiness_blockers": list(readiness["blockers"]) if readiness else [],
        "services": services_report,
        "http_checks": http_checks,
        "issues": issues,
        "warnings": warnings,
        "next_steps": next_steps,
        "note_ports": "Own running services occupying their configured ports are expected and never reported as conflicts.",
    }
    report["exit_code"] = doctor_exit_code(report)
    return report
