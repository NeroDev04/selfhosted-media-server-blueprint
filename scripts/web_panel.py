#!/usr/bin/env python3
"""Localhost-only, read-only / plan-only Web Control Panel (Python stdlib only).

Reuses ``scripts/toolkit/installer_schema.json``, ``scripts/toolkit/installer_core.py``,
and ``scripts/toolkit/installer_i18n.py`` as the SINGLE configuration source of truth.

Security guarantees (Phase 1 — read-only / plan-only):
  - Binds strictly to loopback (``127.0.0.1`` or ``::1``; refuses LAN/0.0.0.0).
  - Requires local authentication (ephemeral random token printed once to stderr
    or ``PANEL_AUTH_TOKEN`` env var >= 16 chars; never accepted in query strings
    or CLI argv; constant-time comparison).
  - Browser session uses ``HttpOnly; SameSite=Strict`` cookie + ``X-CSRF-Token``.
  - Strict ``Host``, ``Origin``, and ``Sec-Fetch-Site`` validation against
    DNS rebinding and CSRF.
  - Strict CSP (no ``unsafe-inline``, no external CDNs), payload size limit
    (64 KiB), JSON content-type enforcement, exact static-file allowlist, and
    sanitized responses/logs (zero secret values or private absolute host paths).
  - Default mode is strictly read-only / plan-only (zero mutating routes).
  - Optional ``--enable-apply`` (CLI-only, loopback-only, never toggleable via HTTP)
    unlocks two-step, single-use-nonce, ``plan_sha256``-bound Apply, separate
    readiness-gated Start, and opt-in ``bootstrap_stack.py`` v2 API-link Apply
    strictly for server-fixed project/env/state/config roots (no host-setup script
    execution, no discovered keys written to ``.env``, no stop/down/prune/update/shell,
    no raw Docker socket inside web containers).
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.parse

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bootstrap_stack  # noqa: E402
from toolkit import bootstrap_presets as bp  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402
from toolkit import installer_i18n as i18n  # noqa: E402
from toolkit.http_client import sanitize_text  # noqa: E402

REPO_ROOT = SCRIPTS_DIR.parent
STATIC_DIR = SCRIPTS_DIR / "web_panel_static"

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
MAX_REQUEST_BYTES = 64 * 1024
SESSION_TTL_SEC = 8 * 3600
NONCE_TTL_SEC = 180.0
LOGIN_MAX_FAILURES = 10
LOGIN_WINDOW_SEC = 60.0
MIN_TOKEN_LEN = 16
SESSION_COOKIE_NAME = "bp_panel_session"
MODE_LABEL = "read_only_plan_only"
MODE_APPLY_LABEL = "authorized_local_apply"
AUTHORIZED_PATH_FIELDS: tuple[str, ...] = (
    "config_dir",
    "data_root",
    "media_dir",
    "transcode_dir",
    "backup_dir",
    "mirror_dir",
)
DISALLOWED_BOOTSTRAP_KEYS = frozenset({
    "url", "urls", "base_url", "host", "port", "ports",
    "config_dir", "env_file", "state_file", "authorized_root",
    "command", "cmd", "args", "argv", "flags", "shell",
    "save_discovered_env", "apply", "yes", "tags", "preset_backup_file",
    "movies_root", "tv_root", "movies_category", "tv_category",
    "radarr_url", "sonarr_url", "prowlarr_url", "sabnzbd_url", "jellyfin_url",
    "api_key", "apikey", "radarr_api_key", "sonarr_api_key", "prowlarr_api_key",
    "sabnzbd_api_key", "jellyfin_api_key",
})
BOOTSTRAP_PROFILE_LABELS: tuple[str, ...] = ("media-management", "usenet", "requests")

STATIC_ALLOWLIST: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

FORBIDDEN_QUERY_KEYS = frozenset({"token", "api_key", "apikey", "password", "secret", "auth"})
HOME_PATH_RE = re.compile(r"/home/[A-Za-z0-9._-]+")
ROOT_PATH_RE = re.compile(r"/root(?=/|\s|$)")
DEV_ID_RE = re.compile(r"\bdev=\d+")

SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
}

ROADMAP_ITEMS: tuple[dict[str, str], ...] = (
    {
        "id": "stage1_doctor_recovery",
        "status": "active",
        "en": "[ACTIVE] Diagnostics & Recovery (#1 + #7): read-only `install.py --doctor`, 0600 recovery journal, exclusive lock, and explicit `--resume`.",
        "de": "[AKTIV] Diagnose & Recovery (#1 + #7): Read-only `install.py --doctor`, 0600-Recovery-Journal, exklusives Lock und explizites `--resume`.",
    },
    {
        "id": "stage3_apply_start",
        "status": "active",
        "en": "[ACTIVE] Authorized local Apply & Start (#3): opt-in via `--enable-apply` CLI flag (default stays read-only/plan-only; zero raw Docker socket).",
        "de": "[AKTIV] Autorisiertes lokales Apply & Start (#3): nur per `--enable-apply` CLI-Flag (Standard bleibt Read-only/Plan-only; kein roher Docker-Socket).",
    },
    {
        "id": "phase2_api_linking",
        "status": "active",
        "en": "[ACTIVE] Local API linking (#4): read-only preview default; opt-in Apply via `--enable-apply` (in-memory discovery only, 0 indexers, Seerr/Bazarr manual).",
        "de": "[AKTIV] Lokale API-Verdrahtung (#4): Read-only-Vorschau Standard; Opt-in-Apply per `--enable-apply` (Key-Discovery nur im RAM, 0 Indexer, Seerr/Bazarr manuell).",
    },
    {
        "id": "phase3_ops",
        "status": "planned",
        "en": "[PLANNED] Next phases (#5, #6, #8): Controlled updates, mount-outage scan guard, synthetic screenshots & ARM64 CI matrix.",
        "de": "[GEPLANT] Nächste Phasen (#5, #6, #8): Kontrollierte Updates, Mount-Ausfall-Schutz, synthetische Screenshots & ARM64-CI-Matrix.",
    },
)


def _config_sha256(cfg: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _validate_single_path_within_root(
    raw: str,
    *,
    field: str,
    repo_root: Path,
    authorized_root: Path,
) -> list[str]:
    errors: list[str] = []
    if authorized_root.is_symlink():
        return ["Authorized storage root is a symlink (refused)."]
    auth_resolved = authorized_root.resolve(strict=False)
    if "\x00" in raw or ".." in Path(raw).parts:
        return [f"Path '{field}' contains invalid traversal segment or null byte."]
    p = Path(raw)
    candidate = p if p.is_absolute() else (repo_root / p)
    if candidate.is_symlink():
        return [f"Path '{field}' must not be a symlink."]
    try:
        candidate.resolve(strict=False).relative_to(auth_resolved)
    except ValueError:
        return [f"Path '{field}' must reside strictly inside the server-authorized storage root."]
    if candidate.is_absolute():
        cur = auth_resolved
        for part in candidate.parts[len(auth_resolved.parts):]:
            cur = cur / part
            if cur.is_symlink():
                errors.append(f"Path '{field}' traverses a symlink component.")
                break
    return errors


def _validate_paths_within_root(
    cfg: dict[str, Any],
    *,
    repo_root: Path,
    authorized_root: Path,
) -> list[str]:
    """Ensure every configured base storage path stays strictly inside the server-fixed root and free of symlinks."""
    errors: list[str] = []
    if authorized_root.is_symlink():
        return ["Authorized storage root is a symlink (refused)."]
    base = cfg.get("base") or {}
    for field in AUTHORIZED_PATH_FIELDS:
        raw = str(base.get(field) or "").strip()
        if not raw:
            continue
        errors.extend(
            _validate_single_path_within_root(
                raw,
                field=field,
                repo_root=repo_root,
                authorized_root=authorized_root,
            )
        )
    return errors


def _scrub_secrets(text: str, secret_values: list[str]) -> str:
    out = text
    for sec in secret_values:
        if sec and len(sec) >= 4:
            out = out.replace(sec, "***")
    return out


def _redact_bootstrap_obj(obj: Any, *, repo_root: Path, secret_values: list[str]) -> Any:
    if isinstance(obj, str):
        return _scrub_secrets(_redact_text(obj, repo_root), secret_values)
    if isinstance(obj, list):
        return [_redact_bootstrap_obj(v, repo_root=repo_root, secret_values=secret_values) for v in obj]
    if isinstance(obj, dict):
        return {k: _redact_bootstrap_obj(v, repo_root=repo_root, secret_values=secret_values) for k, v in obj.items()}
    return obj


def _format_bootstrap_response(
    report: dict[str, Any],
    *,
    profiles: set[str],
    discover_keys: bool,
    plan_sha256: str,
    ports: dict[str, int],
    lang: str,
    repo_root: Path,
    secret_values: list[str],
) -> dict[str, Any]:
    selected_svcs = bootstrap_stack._selected_services_from_profiles(profiles) or set()
    actions_out: list[dict[str, Any]] = []
    for raw_act in report.get("actions") or []:
        st = str(raw_act.get("status") or "")
        detail_raw = str(raw_act.get("detail") or "")
        hint_code = ""
        hint_txt = ""
        if st in ("skipped", "error"):
            hint_code = bootstrap_stack.classify_bootstrap_hint(detail_raw)
            hint_txt = bootstrap_stack.get_hint_text(hint_code, lang)
        display_detail = bootstrap_stack._localize_note(detail_raw, lang) if detail_raw else ""
        ui_status = "missing_key" if (st == "skipped" and hint_code == "missing_key") else st
        actions_out.append(
            {
                "service": str(raw_act.get("service") or ""),
                "kind": str(raw_act.get("kind") or ""),
                "target": str(raw_act.get("target") or ""),
                "status": st,
                "ui_status": ui_status,
                "detail": display_detail,
                "detail_i18n": {
                    "en": detail_raw,
                    "de": bootstrap_stack._localize_note(detail_raw, "de") if detail_raw else "",
                },
                "hint_code": hint_code,
                "hint": hint_txt,
                "hint_i18n": {
                    "en": bootstrap_stack.get_hint_text(hint_code, "en") if hint_code else "",
                    "de": bootstrap_stack.get_hint_text(hint_code, "de") if hint_code else "",
                },
            }
        )
    errors_out: list[dict[str, Any]] = []
    for err_raw in report.get("errors") or []:
        err_s = str(err_raw)
        hc = bootstrap_stack.classify_bootstrap_hint(err_s)
        errors_out.append(
            {
                "message": bootstrap_stack._localize_note(err_s, lang),
                "message_i18n": {
                    "en": err_s,
                    "de": bootstrap_stack._localize_note(err_s, "de"),
                },
                "hint_code": hc,
                "hint": bootstrap_stack.get_hint_text(hc, lang),
                "hint_i18n": {
                    "en": bootstrap_stack.get_hint_text(hc, "en"),
                    "de": bootstrap_stack.get_hint_text(hc, "de"),
                },
            }
        )
    raw_warnings = [str(w) for w in (report.get("warnings") or [])]
    raw_steps = [str(s) for s in (report.get("next_steps") or [])]
    payload = {
        "ok": bool(report.get("ok")),
        "dry_run": bool(report.get("dry_run")),
        "plan_sha256": plan_sha256,
        "selected_profiles": sorted(profiles),
        "configured_services": list(report.get("configured_services") or []),
        "discovered_key_names": list(report.get("discovered_key_names") or []),
        "saved_env_key_names": [],
        "env_modified": False,
        "indexers_configured": 0,
        "discover_keys": bool(discover_keys),
        "preset_profile": str(report.get("preset_profile") or "none"),
        "preset_lang": str(report.get("preset_lang") or "en"),
        "enable_jellyfin_realtime_monitor": bool(report.get("enable_jellyfin_realtime_monitor")),
        "jellyfin_id_naming": bool(report.get("jellyfin_id_naming")),
        "delay_minutes": int(report.get("delay_minutes") or 0),
        "delay_bypass_cf_score": int(report.get("delay_bypass_cf_score") or 0),
        "arr_auto_unmonitor": bool(report.get("arr_auto_unmonitor")),
        "arr_delete_empty_folders": bool(report.get("arr_delete_empty_folders")),
        "arr_remove_completed": bool(report.get("arr_remove_completed")),
        "arr_remove_failed": bool(report.get("arr_remove_failed")),
        "prowlarr_anime_categories": bool(report.get("prowlarr_anime_categories")),
        "sab_low_impact": bool(report.get("sab_low_impact")),
        "sab_safety": bool(report.get("sab_safety")),
        "sab_allow_internal_host": bool(report.get("sab_allow_internal_host")),
        "bazarr_link": bool(report.get("bazarr_link")),
        "bazarr_defaults": bool(report.get("bazarr_defaults")),
        "preset_backup_saved": bool(report.get("preset_backup_saved")),
        "service_ports": {s: p for s, p in sorted(ports.items()) if s in selected_svcs},
        "summary": bootstrap_stack.summarize_bootstrap_actions(report),
        "actions": actions_out,
        "warnings": [bootstrap_stack._localize_note(w, lang) for w in raw_warnings],
        "warnings_i18n": {
            "en": raw_warnings,
            "de": [bootstrap_stack._localize_note(w, "de") for w in raw_warnings],
        },
        "errors": errors_out,
        "next_steps": [bootstrap_stack._localize_note(s, lang) for s in raw_steps],
        "next_steps_i18n": {
            "en": raw_steps,
            "de": [bootstrap_stack._localize_note(s, "de") for s in raw_steps],
        },
    }
    return _redact_bootstrap_obj(payload, repo_root=repo_root, secret_values=secret_values)


def _redact_text(text: str, repo_root: Path = REPO_ROOT) -> str:
    cleaned = sanitize_text(str(text))
    root_s = str(repo_root.resolve())
    if root_s:
        cleaned = cleaned.replace(root_s, ".")
    cleaned = HOME_PATH_RE.sub("<home>", cleaned)
    cleaned = ROOT_PATH_RE.sub("<root>", cleaned)
    cleaned = DEV_ID_RE.sub("dev=<redacted>", cleaned)
    return cleaned


def _redact_obj(obj: Any, repo_root: Path = REPO_ROOT) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj, repo_root)
    if isinstance(obj, list):
        return [_redact_obj(v, repo_root) for v in obj]
    if isinstance(obj, dict):
        return {k: _redact_obj(v, repo_root) for k, v in obj.items()}
    return obj


def _sanitize_status_report(raw: dict[str, Any], *, env_path: Path, schema: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    host = raw.get("host") or {}
    env_exists = env_path.is_file() and not env_path.is_symlink()
    secret_count = 0
    if env_exists:
        env_map = ic._parse_env_file_map(env_path)
        secret_count = sum(1 for k, v in env_map.items() if ic._is_secret_key(k, schema) and v != "")

    checks_out: list[dict[str, Any]] = []
    for chk in raw.get("checks", []):
        checks_out.append(
            {
                "id": chk.get("id"),
                "title": _redact_text(str(chk.get("title", "")), repo_root),
                "status": chk.get("status") if chk.get("status") in ("ok", "warn", "missing") else "unknown",
                "detail": _redact_text(str(chk.get("detail", "")), repo_root),
                "required": bool(chk.get("required")),
            }
        )

    return {
        "schema_version": raw.get("schema_version", ic.SUPPORTED_SCHEMA_VERSION),
        "mode": MODE_LABEL,
        "host": {
            "os": host.get("os") or "unknown",
            "machine": host.get("machine") or "unknown",
            "python": host.get("python") or "unknown",
            "cpu_count": host.get("cpu_count"),
            "mem_total_mib": host.get("mem_total_mib"),
            "root_free_gib": host.get("root_free_gib"),
            "recommended_tier": host.get("recommended_tier") or "unknown",
            "suggested_gpu_overlay": host.get("suggested_gpu_overlay") or "none",
            "docker_available": bool(host.get("docker_available")),
            "docker_compose_available": bool(host.get("docker_compose_available")),
            "ffprobe_available": bool(host.get("ffprobe_available")),
            "docker_gid_detected": bool(host.get("docker_gid")),
            "video_gid_detected": bool(host.get("video_gid")),
            "render_gid_detected": bool(host.get("render_gid")),
            "dri_device_count": len(host.get("dri_devices") or []),
            "nvidia_device": bool(host.get("nvidia_device")),
        },
        "checks": checks_out,
        "env_status": {
            "exists": env_exists,
            "configured_secret_count": secret_count,
        },
        "roadmap": list(ROADMAP_ITEMS),
    }


def _safe_plan(
    config: dict[str, Any],
    schema: dict[str, Any],
    *,
    repo_root: Path,
    host_info: dict[str, Any],
) -> dict[str, Any]:
    plan = ic.build_plan(
        config,
        schema,
        env_example=repo_root / ".env.example",
        env_output=Path("./.env"),
        state_output=Path("./runtime/installer-state.json"),
        host_info=host_info,
        dry_run=True,
    )
    # Force canonical relative display paths and redact any host paths/secrets.
    plan["dry_run"] = True
    plan["env_example"] = ".env.example"
    plan["env_output"] = "./.env"
    plan["state_output"] = "./runtime/installer-state.json"
    plan["env_overrides"] = {
        k: v for k, v in plan.get("env_overrides", {}).items() if not ic._is_secret_key(k, schema)
    }
    plan["env_changes_vs_example"] = {
        k: v for k, v in plan.get("env_changes_vs_example", {}).items() if not ic._is_secret_key(k, schema)
    }
    plan["plan_sha256"] = ic.compute_plan_sha256(plan)
    return _redact_obj(plan, repo_root)


class PanelState:
    """In-memory session, rate-limit, single-use nonce, and cached schema state."""

    def __init__(
        self,
        *,
        auth_token: str,
        repo_root: Path = REPO_ROOT,
        static_dir: Path = STATIC_DIR,
        schema_path: Path = ic.DEFAULT_SCHEMA_PATH,
        env_status_path: Path | None = None,
        state_output_path: Path | None = None,
        authorized_data_root: Path | None = None,
        enable_apply: bool = False,
        nonce_ttl_sec: float = NONCE_TTL_SEC,
        prereq_fn: Any = ic.check_prerequisites,
        runner: Any = subprocess.run,
        which: Any = shutil.which,
        bootstrap_http_client: Any = None,
        bootstrap_timeout_sec: float = 5.0,
    ) -> None:
        if len(auth_token) < MIN_TOKEN_LEN:
            raise ValueError(f"Panel auth token must be at least {MIN_TOKEN_LEN} characters.")
        self._auth_token = auth_token
        self.repo_root = repo_root
        self.static_dir = static_dir
        self.schema = ic.load_schema(schema_path)
        self.env_example_path = repo_root / ".env.example"
        self.env_status_path = env_status_path if env_status_path is not None else (repo_root / ".env")
        self.state_output_path = state_output_path if state_output_path is not None else (repo_root / "runtime" / "installer-state.json")
        self.authorized_data_root = authorized_data_root if authorized_data_root is not None else (repo_root / "runtime")
        self.enable_apply = bool(enable_apply)
        self.mode_label = MODE_APPLY_LABEL if self.enable_apply else MODE_LABEL
        self._nonce_ttl_sec = float(nonce_ttl_sec)
        self._prereq_fn = prereq_fn
        self._runner = runner
        self._which = which
        self._bootstrap_http_client = bootstrap_http_client
        self._bootstrap_timeout_sec = max(1.0, min(float(bootstrap_timeout_sec), 15.0))
        self._lock = threading.Lock()
        self._mutation_lock = threading.Lock()
        self._sessions: dict[str, tuple[str, float]] = {}  # sid -> (csrf_token, expires_at)
        self._nonces: dict[str, dict[str, Any]] = {}  # nonce -> bound record
        self._last_applied: dict[str, Any] | None = None
        self._login_failures: list[float] = []

    def issue_nonce(
        self,
        *,
        session_key: str,
        action: str,
        plan_sha256: str,
        config_sha256: str,
    ) -> str:
        nonce = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_nonces_locked()
            self._nonces[nonce] = {
                "session_key": session_key,
                "action": action,
                "plan_sha256": plan_sha256,
                "config_sha256": config_sha256,
                "expires_at": time.monotonic() + self._nonce_ttl_sec,
            }
        return nonce

    def consume_nonce(
        self,
        *,
        nonce: str,
        session_key: str,
        action: str,
        plan_sha256: str,
        config_sha256: str,
    ) -> tuple[bool, str]:
        if not isinstance(nonce, str) or not nonce:
            return False, "nonce_missing"
        with self._lock:
            self._prune_nonces_locked()
            entry = self._nonces.pop(nonce, None)
        if entry is None:
            return False, "nonce_invalid_or_replayed"
        if time.monotonic() >= float(entry["expires_at"]):
            return False, "nonce_expired"
        if entry["session_key"] != session_key:
            return False, "nonce_session_mismatch"
        if entry["action"] != action:
            return False, "nonce_action_mismatch"
        if entry["config_sha256"] != config_sha256:
            return False, "config_drift"
        if entry["plan_sha256"] != plan_sha256:
            return False, "plan_drift"
        return True, ""

    def _prune_nonces_locked(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._nonces.items() if now >= float(v["expires_at"])]
        for k in expired:
            self._nonces.pop(k, None)

    def record_applied(self, *, session_key: str, plan_sha256: str, config_sha256: str, env_sha256: str) -> None:
        with self._lock:
            self._last_applied = {
                "session_key": session_key,
                "plan_sha256": plan_sha256,
                "config_sha256": config_sha256,
                "env_sha256": env_sha256,
            }

    def get_applied(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._last_applied) if self._last_applied is not None else None

    def verify_token(self, candidate: str) -> bool:
        if not isinstance(candidate, str) or not candidate:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), self._auth_token.encode("utf-8"))

    def login_rate_limited(self) -> bool:
        now = time.monotonic()
        with self._lock:
            self._login_failures = [t for t in self._login_failures if (now - t) < LOGIN_WINDOW_SEC]
            return len(self._login_failures) >= LOGIN_MAX_FAILURES

    def record_login_failure(self) -> None:
        with self._lock:
            self._login_failures.append(time.monotonic())

    def create_session(self) -> tuple[str, str]:
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_sessions_locked()
            self._sessions[sid] = (csrf, time.monotonic() + SESSION_TTL_SEC)
        return sid, csrf

    def get_session_csrf(self, sid: str) -> str | None:
        if not sid:
            return None
        with self._lock:
            self._prune_sessions_locked()
            entry = self._sessions.get(sid)
            return entry[0] if entry else None

    def revoke_session(self, sid: str) -> None:
        if not sid:
            return
        with self._lock:
            self._sessions.pop(sid, None)

    def _prune_sessions_locked(self) -> None:
        now = time.monotonic()
        expired = [k for k, (_csrf, exp) in self._sessions.items() if now >= exp]
        for k in expired:
            self._sessions.pop(k, None)

    def sanitized_status(self) -> tuple[dict[str, Any], dict[str, Any]]:
        raw = self._prereq_fn()
        out = _sanitize_status_report(raw, env_path=self.env_status_path, schema=self.schema, repo_root=self.repo_root)
        out["mode"] = self.mode_label
        out["apply_enabled"] = self.enable_apply
        rec_info = ic.read_recovery_state(self.state_output_path)
        rec_data = rec_info["data"] if rec_info["exists"] and not rec_info["corrupt"] and not rec_info["symlink"] else None
        out["recovery"] = {
            "exists": bool(rec_info["exists"]),
            "corrupt": bool(rec_info["corrupt"]),
            "symlink": bool(rec_info["symlink"]),
            "install_in_progress": bool(rec_data.get("install_in_progress")) if rec_data else False,
            "phase": str(rec_data.get("phase") or "") if rec_data else "",
        }
        return out, raw["host"]


def _make_handler(state: PanelState, allowed_port: int) -> type[BaseHTTPRequestHandler]:
    def _allowed_hosts() -> set[str]:
        port = allowed_port
        return {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}

    def _allowed_origins() -> set[str]:
        port = allowed_port
        return {f"http://127.0.0.1:{port}", f"http://localhost:{port}", f"http://[::1]:{port}"}

    class PanelHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Never log raw query strings, bodies, cookies, tokens, or host paths.
            path = urllib.parse.urlsplit(getattr(self, "path", "/")).path
            code = args[1] if len(args) > 1 else "-"
            sys.stderr.write(f"[web-panel] {self.command} {path} -> {code}\n")

        def _send_headers(self, status: int, content_type: str, length: int, extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            if status != 204:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(length))
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()

        def _send_json(self, status: int, payload: Any, extra: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
            self._send_headers(status, "application/json; charset=utf-8", len(body), extra=extra)
            self.wfile.write(body)

        def _send_bytes(self, status: int, content_type: str, body: bytes, extra: dict[str, str] | None = None) -> None:
            self._send_headers(status, content_type, len(body), extra=extra)
            if status != 204 and body:
                self.wfile.write(body)

        def _check_host_and_fetch(self, *, is_post: bool) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            allowed_h = _allowed_hosts()
            if host not in allowed_h:
                self._send_json(403, {"error": "forbidden_host"})
                return False
            sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sfs == "cross-site":
                self._send_json(403, {"error": "forbidden_cross_site"})
                return False
            origin = (self.headers.get("Origin") or "").strip().lower()
            if is_post and origin and origin not in _allowed_origins():
                self._send_json(403, {"error": "forbidden_origin"})
                return False
            return True

        def _check_query_clean(self, raw_query: str) -> dict[str, list[str]] | None:
            qs = urllib.parse.parse_qs(raw_query, keep_blank_values=False)
            for k in qs:
                if k.lower() in FORBIDDEN_QUERY_KEYS:
                    self._send_json(400, {"error": "credentials_in_query_forbidden"})
                    return None
            return qs

        def _cookie_sid(self) -> str:
            raw_cookie = self.headers.get("Cookie") or ""
            if not raw_cookie:
                return ""
            jar = cookies.SimpleCookie()
            try:
                jar.load(raw_cookie)
            except cookies.CookieError:
                return ""
            m = jar.get(SESSION_COOKIE_NAME)
            return m.value if m else ""

        def _auth_kind(self) -> str | None:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
                if state.verify_token(token):
                    return "bearer"
                return None
            sid = self._cookie_sid()
            if sid and state.get_session_csrf(sid) is not None:
                return "cookie"
            return None

        def _require_auth(self, *, require_csrf: bool = False) -> bool:
            kind = self._auth_kind()
            if kind is None:
                self._send_json(401, {"error": "unauthorized"})
                return False
            if require_csrf and kind == "cookie":
                expected = state.get_session_csrf(self._cookie_sid()) or ""
                provided = (self.headers.get("X-CSRF-Token") or "").strip()
                if not expected or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
                    self._send_json(403, {"error": "invalid_csrf_token"})
                    return False
            return True

        def _session_key(self) -> str:
            kind = self._auth_kind()
            if kind == "cookie":
                return f"cookie:{self._cookie_sid()}"
            if kind == "bearer":
                auth = (self.headers.get("Authorization") or "").strip()
                return "bearer:" + hashlib.sha256(auth[7:].strip().encode("utf-8")).hexdigest()
            return ""

        def _read_json_body(self) -> dict[str, Any] | None:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json(415, {"error": "unsupported_media_type"})
                return None
            if (self.headers.get("Transfer-Encoding") or "").strip():
                self._send_json(400, {"error": "chunked_encoding_unsupported"})
                return None
            raw_len = (self.headers.get("Content-Length") or "").strip()
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json(400, {"error": "invalid_content_length"})
                return None
            if length < 0:
                self._send_json(400, {"error": "invalid_content_length"})
                return None
            if length > MAX_REQUEST_BYTES:
                self._send_json(413, {"error": "payload_too_large"})
                return None
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "invalid_json"})
                return None
            if not isinstance(obj, dict):
                self._send_json(400, {"error": "json_object_required"})
                return None
            return obj

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_host_and_fetch(is_post=False):
                return
            parts = urllib.parse.urlsplit(self.path)
            path = parts.path
            qs = self._check_query_clean(parts.query)
            if qs is None:
                return

            if path == "/favicon.ico":
                self._send_bytes(204, "image/x-icon", b"")
                return

            if path in STATIC_ALLOWLIST:
                fname, ctype = STATIC_ALLOWLIST[path]
                target = (state.static_dir / fname).resolve()
                if state.static_dir.resolve() not in target.parents or not target.is_file():
                    self._send_json(404, {"error": "not_found"})
                    return
                self._send_bytes(200, ctype, target.read_bytes())
                return

            if path == "/api/health":
                self._send_json(200, {"ok": True, "mode": state.mode_label, "apply_enabled": state.enable_apply})
                return

            if path == "/api/auth/session":
                sid = self._cookie_sid()
                csrf = state.get_session_csrf(sid)
                self._send_json(
                    200,
                    {"authenticated": csrf is not None, "csrf_token": csrf or "", "mode": state.mode_label, "apply_enabled": state.enable_apply},
                )
                return

            if path == "/api/status":
                if not self._require_auth():
                    return
                status, _host = state.sanitized_status()
                self._send_json(200, status)
                return

            if path == "/api/schema":
                if not self._require_auth():
                    return
                self._send_json(200, state.schema)
                return

            if path in ("/api/i18n/en", "/api/i18n/de"):
                if not self._require_auth():
                    return
                lang = path.rsplit("/", 1)[-1]
                self._send_json(200, i18n.load_i18n_catalog(lang))
                return

            if path == "/api/bootstrap":
                if not self._require_auth():
                    return
                raw_lang = (qs.get("lang") or [i18n.DEFAULT_LANG])[0].strip().lower()
                lang = raw_lang if raw_lang in i18n.SUPPORTED_LANGS else i18n.DEFAULT_LANG
                status, _host = state.sanitized_status()
                self._send_json(
                    200,
                    {
                        "mode": state.mode_label,
                        "apply_enabled": state.enable_apply,
                        "lang": lang,
                        "schema": state.schema,
                        "i18n": {
                            "en": i18n.load_i18n_catalog("en"),
                            "de": i18n.load_i18n_catalog("de"),
                        },
                        "defaults": ic.default_config(state.schema),
                        "status": status,
                    },
                )
                return

            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_host_and_fetch(is_post=True):
                return
            parts = urllib.parse.urlsplit(self.path)
            path = parts.path
            if self._check_query_clean(parts.query) is None:
                return

            if path == "/api/auth/login":
                if state.login_rate_limited():
                    self._send_json(429, {"error": "too_many_attempts"})
                    return
                body = self._read_json_body()
                if body is None:
                    return
                token = body.get("token")
                if not isinstance(token, str) or not state.verify_token(token):
                    state.record_login_failure()
                    self._send_json(401, {"error": "invalid_token"})
                    return
                sid, csrf = state.create_session()
                cookie_hdr = f"{SESSION_COOKIE_NAME}={sid}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_TTL_SEC}"
                self._send_json(
                    200,
                    {"authenticated": True, "csrf_token": csrf, "mode": state.mode_label, "apply_enabled": state.enable_apply},
                    extra={"Set-Cookie": cookie_hdr},
                )
                return

            if path == "/api/auth/logout":
                if not self._require_auth(require_csrf=True):
                    return
                state.revoke_session(self._cookie_sid())
                clear = f"{SESSION_COOKIE_NAME}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
                self._send_json(200, {"authenticated": False}, extra={"Set-Cookie": clear})
                return

            if path == "/api/validate":
                if not self._require_auth(require_csrf=True):
                    return
                body = self._read_json_body()
                if body is None:
                    return
                raw_cfg = body.get("config", body)
                val = _redact_obj(ic.validate_config(raw_cfg, state.schema), state.repo_root)
                self._send_json(200, val)
                return

            if path == "/api/plan":
                if not self._require_auth(require_csrf=True):
                    return
                body = self._read_json_body()
                if body is None:
                    return
                raw_cfg = body.get("config", body)
                try:
                    ic.normalize_config(raw_cfg, state.schema)
                except ValueError as exc:
                    val = _redact_obj(ic.validate_config(raw_cfg, state.schema), state.repo_root)
                    self._send_json(400, {"error": _redact_text(str(exc), state.repo_root), "validation": val})
                    return
                _status, host_info = state.sanitized_status()
                plan = _safe_plan(raw_cfg, state.schema, repo_root=state.repo_root, host_info=host_info)
                req_lang = str(body.get("lang") or "").strip().lower()
                if req_lang == "de":
                    val = plan.get("validation") or {}
                    plan["localized"] = {
                        "errors": [i18n.localize_message(str(m), "de", schema=state.schema) for m in val.get("errors") or []],
                        "warnings": [i18n.localize_message(str(m), "de", schema=state.schema) for m in val.get("warnings") or []],
                        "confirmation_reasons": [
                            i18n.localize_message(str(c.get("reason", "")), "de", schema=state.schema)
                            for c in val.get("requires_confirmations") or []
                        ],
                        "manual_next_steps": [
                            i18n.localize_message(str(m), "de", schema=state.schema)
                            for m in plan.get("manual_next_steps") or []
                        ],
                    }
                self._send_json(200, plan)
                return

            if path == "/api/export":
                if not self._require_auth(require_csrf=True):
                    return
                body = self._read_json_body()
                if body is None:
                    return
                kind = str(body.get("kind") or "config").strip().lower()
                if kind not in ("config", "plan"):
                    self._send_json(400, {"error": "invalid_export_kind"})
                    return
                raw_cfg = body.get("config")
                if not isinstance(raw_cfg, dict):
                    self._send_json(400, {"error": "config_object_required"})
                    return
                try:
                    clean_cfg = ic.normalize_config(raw_cfg, state.schema)
                except ValueError as exc:
                    self._send_json(400, {"error": _redact_text(str(exc), state.repo_root)})
                    return
                if kind == "config":
                    out_payload = clean_cfg
                    fname = "installer-config.json"
                else:
                    _status, host_info = state.sanitized_status()
                    out_payload = _safe_plan(clean_cfg, state.schema, repo_root=state.repo_root, host_info=host_info)
                    fname = "installer-plan.json"
                self._send_json(
                    200,
                    out_payload,
                    extra={"Content-Disposition": f'attachment; filename="{fname}"'},
                )
                return

            if path in ("/api/apply/prepare", "/api/apply", "/api/start/prepare", "/api/start"):
                if not state.enable_apply:
                    self._send_json(404, {"error": "not_found"})
                    return
                if not self._require_auth(require_csrf=True):
                    return
                body = self._read_json_body()
                if body is None:
                    return
                raw_cfg = body.get("config")
                if not isinstance(raw_cfg, dict):
                    self._send_json(400, {"error": "config_object_required"})
                    return
                try:
                    clean_cfg = ic.normalize_config(raw_cfg, state.schema)
                except ValueError as exc:
                    self._send_json(400, {"error": _redact_text(str(exc), state.repo_root)})
                    return

                path_errs = _validate_paths_within_root(
                    clean_cfg,
                    repo_root=state.repo_root,
                    authorized_root=state.authorized_data_root,
                )
                if path_errs:
                    self._send_json(400, {"error": "invalid_storage_path", "details": [_redact_text(e, state.repo_root) for e in path_errs]})
                    return

                rec_info = ic.read_recovery_state(state.state_output_path)
                if rec_info["symlink"] or rec_info["corrupt"]:
                    self._send_json(
                        409,
                        {
                            "error": "recovery_inconsistent",
                            "detail": _redact_text(rec_info["error"], state.repo_root),
                            "hint": "Run `python3 scripts/install.py --doctor` locally to inspect state.",
                        },
                    )
                    return
                rec_data = rec_info["data"] if rec_info["exists"] else None
                if rec_data and rec_data.get("install_in_progress"):
                    phase = str(rec_data.get("phase") or "unknown")
                    self._send_json(
                        409,
                        {
                            "error": "recovery_incomplete",
                            "phase": phase,
                            "hint": "Run `python3 scripts/install.py --doctor` and resume explicitly via CLI `--resume --apply`.",
                        },
                    )
                    return

                _status, host_info = state.sanitized_status()
                plan_raw = ic.build_plan(
                    clean_cfg,
                    state.schema,
                    env_example=state.env_example_path,
                    env_output=state.env_status_path,
                    state_output=state.state_output_path,
                    host_info=host_info,
                    dry_run=True,
                )
                plan_sha = ic.compute_plan_sha256(plan_raw)
                cfg_sha = _config_sha256(clean_cfg)
                safe_plan = _safe_plan(clean_cfg, state.schema, repo_root=state.repo_root, host_info=host_info)
                sess_key = self._session_key()

                if path == "/api/apply/prepare":
                    if not plan_raw["validation"]["valid"]:
                        self._send_json(400, {"error": "validation_failed", "validation": safe_plan["validation"]})
                        return
                    nonce = state.issue_nonce(session_key=sess_key, action="apply", plan_sha256=plan_sha, config_sha256=cfg_sha)
                    self._send_json(
                        200,
                        {
                            "action": "apply",
                            "nonce": nonce,
                            "expires_in_sec": int(state._nonce_ttl_sec),
                            "plan_sha256": plan_sha,
                            "requires_overwrite": bool(plan_raw["existing_env_detected"]),
                            "requires_confirm_risky": bool(plan_raw["validation"]["requires_confirmations"]),
                            "preserved_secret_count": int(plan_raw["existing_env_preserved_secrets_count"]),
                            "plan": safe_plan,
                        },
                    )
                    return

                if path == "/api/apply":
                    if body.get("confirm_apply") is not True:
                        self._send_json(400, {"error": "confirm_apply_required"})
                        return
                    if not plan_raw["validation"]["valid"]:
                        self._send_json(400, {"error": "validation_failed", "validation": safe_plan["validation"]})
                        return
                    if not state._mutation_lock.acquire(blocking=False):
                        self._send_json(409, {"error": "concurrent_mutation"})
                        return
                    try:
                        req_plan_sha = str(body.get("plan_sha256") or "")
                        if req_plan_sha != plan_sha:
                            self._send_json(409, {"error": "plan_drift"})
                            return
                        ok_n, n_err = state.consume_nonce(
                            nonce=str(body.get("nonce") or ""),
                            session_key=sess_key,
                            action="apply",
                            plan_sha256=plan_sha,
                            config_sha256=cfg_sha,
                        )
                        if not ok_n:
                            self._send_json(409, {"error": n_err})
                            return
                        allow_overwrite = bool(body.get("allow_overwrite") is True)
                        confirm_risky = str(body.get("confirm_risky_text") or "") == "CONFIRM"
                        if plan_raw["existing_env_detected"] and not allow_overwrite:
                            self._send_json(409, {"error": "overwrite_confirmation_required"})
                            return
                        if plan_raw["validation"]["requires_confirmations"] and not confirm_risky:
                            self._send_json(409, {"error": "risk_confirmation_required"})
                            return
                        try:
                            res = ic.apply_plan(
                                clean_cfg,
                                state.schema,
                                env_example=state.env_example_path,
                                env_output=state.env_status_path,
                                state_output=state.state_output_path,
                                repo_root=state.repo_root,
                                host_info=host_info,
                                dry_run=False,
                                allow_overwrite=allow_overwrite,
                                confirm_risky=confirm_risky,
                                run_host_setup=False,
                                resume=False,
                            )
                        except ValueError as exc:
                            self._send_json(409, {"applied": False, "error": _redact_text(str(exc), state.repo_root)})
                            return
                        if not res["applied"]:
                            err_txt = _redact_text(str(res.get("error") or "apply_failed"), state.repo_root)
                            self._send_json(
                                409,
                                {
                                    "applied": False,
                                    "error": err_txt,
                                    "hint": "Run `python3 scripts/install.py --doctor` locally to inspect state.",
                                },
                            )
                            return
                        state.record_applied(
                            session_key=sess_key,
                            plan_sha256=plan_sha,
                            config_sha256=cfg_sha,
                            env_sha256=ic._sha256_file(state.env_status_path),
                        )
                        self._send_json(
                            200,
                            {
                                "applied": True,
                                "plan_sha256": plan_sha,
                                "actions_taken": [_redact_text(a, state.repo_root) for a in res.get("actions_taken", [])],
                                "compose_command": safe_plan["compose_command"],
                                "next_step": "Optionally check readiness and start the exact applied stack separately.",
                            },
                        )
                    finally:
                        state._mutation_lock.release()
                    return

                # /api/start/prepare & /api/start require exact previously applied plan in this session
                applied = state.get_applied()
                if not applied or applied["session_key"] != sess_key:
                    self._send_json(409, {"error": "apply_required_first"})
                    return
                if applied["plan_sha256"] != plan_sha or applied["config_sha256"] != cfg_sha:
                    self._send_json(409, {"error": "applied_plan_mismatch"})
                    return
                if ic._sha256_file(state.env_status_path) != applied["env_sha256"]:
                    self._send_json(409, {"error": "env_modified_after_apply"})
                    return

                if path == "/api/start/prepare":
                    readiness = ic.check_start_readiness(
                        plan_raw,
                        env_output=state.env_status_path,
                        repo_root=state.repo_root,
                        runner=state._runner,
                        which=state._which,
                    )
                    nonce = (
                        state.issue_nonce(session_key=sess_key, action="start", plan_sha256=plan_sha, config_sha256=cfg_sha)
                        if readiness["ready"]
                        else ""
                    )
                    raw_blockers = [_redact_text(b, state.repo_root) for b in readiness.get("blockers", [])]
                    raw_warnings = [_redact_text(w, state.repo_root) for w in readiness.get("warnings", [])]
                    self._send_json(
                        200,
                        {
                            "action": "start",
                            "ready": bool(readiness["ready"]),
                            "plan_sha256": plan_sha,
                            "nonce": nonce,
                            "expires_in_sec": int(state._nonce_ttl_sec) if nonce else 0,
                            "blockers": raw_blockers,
                            "blockers_i18n": {
                                "en": raw_blockers,
                                "de": [i18n.localize_message(b, "de", schema=state.schema) for b in raw_blockers],
                            },
                            "warnings": raw_warnings,
                            "warnings_i18n": {
                                "en": raw_warnings,
                                "de": [i18n.localize_message(w, "de", schema=state.schema) for w in raw_warnings],
                            },
                            "compose_command_display": safe_plan["compose_command"],
                        },
                    )
                    return

                # /api/start
                if body.get("confirm_start") is not True:
                    self._send_json(400, {"error": "confirm_start_required"})
                    return
                if not state._mutation_lock.acquire(blocking=False):
                    self._send_json(409, {"error": "concurrent_mutation"})
                    return
                try:
                    if str(body.get("plan_sha256") or "") != plan_sha:
                        self._send_json(409, {"error": "plan_drift"})
                        return
                    ok_n, n_err = state.consume_nonce(
                        nonce=str(body.get("nonce") or ""),
                        session_key=sess_key,
                        action="start",
                        plan_sha256=plan_sha,
                        config_sha256=cfg_sha,
                    )
                    if not ok_n:
                        self._send_json(409, {"error": n_err})
                        return
                    start_res = ic.start_stack(
                        plan_raw,
                        env_output=state.env_status_path,
                        repo_root=state.repo_root,
                        dry_run=False,
                        start_requested=True,
                        runner=state._runner,
                        which=state._which,
                    )
                    if not start_res["started"]:
                        rdy = start_res.get("readiness") or {}
                        self._send_json(
                            409,
                            {
                                "started": False,
                                "reason": start_res.get("reason", "start_failed"),
                                "error": _redact_text(str(start_res.get("error") or ""), state.repo_root),
                                "blockers": [_redact_text(b, state.repo_root) for b in rdy.get("blockers", [])],
                                "warnings": [_redact_text(w, state.repo_root) for w in rdy.get("warnings", [])],
                                "hint": "Run `python3 scripts/install.py --doctor` locally to inspect state.",
                            },
                        )
                        return
                    self._send_json(
                        200,
                        {
                            "started": True,
                            "plan_sha256": plan_sha,
                            "compose_command_display": safe_plan["compose_command"],
                        },
                    )
                finally:
                    state._mutation_lock.release()
                return

            if path in ("/api/bootstrap/preview", "/api/bootstrap/apply"):
                is_apply = path == "/api/bootstrap/apply"
                if is_apply and not state.enable_apply:
                    self._send_json(404, {"error": "not_found"})
                    return
                if not self._require_auth(require_csrf=True):
                    return
                body = self._read_json_body()
                if body is None:
                    return
                bad_keys = sorted(k for k in body if str(k).lower() in DISALLOWED_BOOTSTRAP_KEYS)
                if bad_keys:
                    self._send_json(400, {"error": "disallowed_bootstrap_parameter", "fields": bad_keys})
                    return
                raw_cfg = body.get("config")
                if not isinstance(raw_cfg, dict):
                    self._send_json(400, {"error": "config_object_required"})
                    return
                try:
                    clean_cfg = ic.normalize_config(raw_cfg, state.schema)
                except ValueError as exc:
                    self._send_json(400, {"error": _redact_text(str(exc), state.repo_root)})
                    return
                path_errs = _validate_paths_within_root(
                    clean_cfg,
                    repo_root=state.repo_root,
                    authorized_root=state.authorized_data_root,
                )
                if path_errs:
                    self._send_json(400, {"error": "invalid_storage_path", "details": [_redact_text(e, state.repo_root) for e in path_errs]})
                    return
                discover_keys = body.get("discover_keys") is True
                raw_preset = body.get("preset_profile", "none")
                raw_preset_lang = body.get("preset_lang", "en")
                if not isinstance(raw_preset, str) or not isinstance(raw_preset_lang, str):
                    self._send_json(400, {"error": "invalid_preset_option"})
                    return
                raw_jf_rt = body.get("enable_jellyfin_realtime_monitor", False)
                if not isinstance(raw_jf_rt, bool):
                    self._send_json(400, {"error": "invalid_preset_option", "detail": "enable_jellyfin_realtime_monitor must be a boolean."})
                    return
                enable_jf_rt = raw_jf_rt
                try:
                    preset_profile, preset_lang = bp.validate_preset_options(raw_preset, raw_preset_lang)
                    preset_extras = bp.validate_preset_extras(
                        jellyfin_id_naming=body.get("jellyfin_id_naming", False),
                        delay_minutes=body.get("delay_minutes", 0),
                        delay_bypass_cf_score=body.get("delay_bypass_cf_score", 0),
                        arr_auto_unmonitor=body.get("arr_auto_unmonitor", False),
                        arr_delete_empty_folders=body.get("arr_delete_empty_folders", False),
                        arr_remove_completed=body.get("arr_remove_completed", False),
                        arr_remove_failed=body.get("arr_remove_failed", False),
                        prowlarr_anime_categories=body.get("prowlarr_anime_categories", False),
                        sab_low_impact=body.get("sab_low_impact", False),
                        sab_safety=body.get("sab_safety", False),
                        sab_allow_internal_host=body.get("sab_allow_internal_host", False),
                        bazarr_link=body.get("bazarr_link", False),
                        bazarr_defaults=body.get("bazarr_defaults", False),
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": "invalid_preset_option", "detail": str(exc)})
                    return
                any_preset_enabled = (
                    preset_profile != "none"
                    or preset_extras["jellyfin_id_naming"]
                    or preset_extras["delay_minutes"] > 0
                    or preset_extras["delay_bypass_cf_score"] > 0
                    or preset_extras["arr_auto_unmonitor"]
                    or preset_extras["arr_delete_empty_folders"]
                    or preset_extras["arr_remove_completed"]
                    or preset_extras["arr_remove_failed"]
                    or preset_extras["prowlarr_anime_categories"]
                    or preset_extras["sab_low_impact"]
                    or preset_extras["sab_safety"]
                    or preset_extras["sab_allow_internal_host"]
                    or preset_extras["bazarr_link"]
                    or preset_extras["bazarr_defaults"]
                )
                req_lang = str(body.get("lang") or "en").strip().lower()
                lang = req_lang if req_lang in i18n.SUPPORTED_LANGS else i18n.DEFAULT_LANG
                if is_apply and body.get("confirm_bootstrap") is not True:
                    self._send_json(400, {"error": "confirm_bootstrap_required"})
                    return

                def _prepare_ctx() -> tuple[dict[str, Any] | None, tuple[int, dict[str, Any]] | None]:
                    rec_info = ic.read_recovery_state(state.state_output_path)
                    if rec_info["symlink"] or rec_info["corrupt"]:
                        return None, (
                            409,
                            {
                                "error": "recovery_inconsistent",
                                "detail": _redact_text(rec_info["error"], state.repo_root),
                                "hint": bootstrap_stack.get_hint_text("recovery_incomplete", lang),
                            },
                        )
                    rec_data = rec_info["data"] if rec_info["exists"] else None
                    if rec_data and rec_data.get("install_in_progress"):
                        return None, (
                            409,
                            {
                                "error": "recovery_incomplete",
                                "phase": str(rec_data.get("phase") or "unknown"),
                                "hint": bootstrap_stack.get_hint_text("recovery_incomplete", lang),
                            },
                        )
                    if state.env_status_path.is_symlink():
                        return None, (
                            409,
                            {
                                "error": "env_symlink_refused",
                                "hint": bootstrap_stack.get_hint_text("path_blocked", lang),
                            },
                        )
                    env_map = bootstrap_stack.load_env_file(state.env_status_path)
                    try:
                        ports = bootstrap_stack.resolve_service_ports(env_map)
                    except ValueError as exc:
                        err_en = _redact_text(str(exc), state.repo_root)
                        return None, (
                            400,
                            {
                                "error": err_en,
                                "error_i18n": {"en": err_en, "de": i18n.localize_message(err_en, "de", schema=state.schema)},
                            },
                        )
                    if state.state_output_path.is_symlink():
                        return None, (
                            409,
                            {
                                "error": "state_symlink_refused",
                                "hint": bootstrap_stack.get_hint_text("path_blocked", lang),
                            },
                        )
                    state_cfg: dict[str, Any] | None = None
                    if state.state_output_path.is_file():
                        try:
                            state_cfg = ic.load_config_file(state.state_output_path, state.schema)
                        except (OSError, ValueError, json.JSONDecodeError):
                            return None, (
                                409,
                                {
                                    "error": "state_invalid",
                                    "hint": bootstrap_stack.get_hint_text("recovery_incomplete", lang),
                                },
                            )
                        state_profiles = set(state_cfg.get("profiles") or [])
                        if set(clean_cfg.get("profiles") or []) != state_profiles:
                            return None, (
                                409,
                                {
                                    "error": "state_profile_mismatch",
                                    "hint": (
                                        "Profilauswahl weicht vom angewendeten State ab. Zuerst den Plan anwenden oder die gespeicherten Profile wählen."
                                        if lang == "de"
                                        else "Profile selection differs from applied state. Apply the updated plan first or select the applied profiles."
                                    ),
                                },
                            )
                        profiles = state_profiles
                    else:
                        profiles = set(clean_cfg.get("profiles") or [])

                    active_bs_svcs = (bootstrap_stack._selected_services_from_profiles(profiles) or set()) & set(bootstrap_stack.DEFAULT_SERVICE_PORTS)
                    port_conflicts = ic.find_host_port_conflicts(
                        ports,
                        active_services=active_bs_svcs,
                        port_env_keys=bootstrap_stack.PORT_ENV_KEYS,
                    )
                    if port_conflicts:
                        en_msg = "; ".join(port_conflicts)
                        de_msg = "; ".join(bootstrap_stack._localize_note(c, "de") for c in port_conflicts)
                        return None, (
                            400,
                            {
                                "error": en_msg,
                                "error_i18n": {"en": en_msg, "de": de_msg},
                                "conflicts": port_conflicts,
                                "hint": de_msg if lang == "de" else en_msg,
                            },
                        )

                    cfg_dir: Path | None = None
                    secret_vals = [
                        v for k, v in env_map.items()
                        if v and (ic._is_secret_key(k, state.schema) or k in bootstrap_stack.KEY_FILE_SPECS or k == "JELLYFIN_API_KEY")
                    ]
                    if discover_keys:
                        env_cd = env_map.get("CONFIG_DIR", "").strip()
                        state_cd = (
                            str((state_cfg.get("base") or {}).get("config_dir") or "").strip()
                            if isinstance(state_cfg, dict)
                            else ""
                        )
                        cfg_cd = str((clean_cfg.get("base") or {}).get("config_dir") or "").strip()
                        # Explicit .env CONFIG_DIR always wins (and fails closed if outside authorized root);
                        # otherwise prefer applied state, then validated request config, then <authorized_root>/config.
                        raw_cd = env_cd or state_cd or cfg_cd or str(state.authorized_data_root / "config")
                        cd_errs = _validate_single_path_within_root(
                            raw_cd,
                            field="config_dir",
                            repo_root=state.repo_root,
                            authorized_root=state.authorized_data_root,
                        )
                        if cd_errs:
                            return None, (
                                400,
                                {
                                    "error": "invalid_config_dir",
                                    "details": [_redact_text(e, state.repo_root) for e in cd_errs],
                                    "hint": bootstrap_stack.get_hint_text("path_blocked", lang),
                                },
                            )
                        p_cd = Path(raw_cd)
                        cfg_dir = p_cd if p_cd.is_absolute() else (state.repo_root / p_cd)
                        selected_svcs = bootstrap_stack._selected_services_from_profiles(profiles) or set()
                        disc_map, _disc_names, _disc_w = bootstrap_stack.discover_local_api_keys(
                            cfg_dir,
                            services=selected_svcs,
                            authorized_root=state.authorized_data_root,
                        )
                        secret_vals.extend(v for v in disc_map.values() if v)

                    # Read-only preview strictly against server-known loopback endpoints (never writes .env!)
                    preview = bootstrap_stack.run_bootstrap(
                        env_map,
                        apply=False,
                        use_loopback=True,
                        use_os_env=False,
                        service_ports=ports,
                        force_internal_urls=True,
                        http_client=state._bootstrap_http_client,
                        profiles=profiles,
                        discover_keys=discover_keys,
                        config_dir=cfg_dir,
                        authorized_config_root=state.authorized_data_root,
                        save_discovered_env=False,
                        env_file_path=None,
                        http_timeout=state._bootstrap_timeout_sec,
                        preset_profile=preset_profile,
                        preset_lang=preset_lang,
                        preset_backup_file=None,
                        enable_jellyfin_realtime_monitor=enable_jf_rt,
                        **preset_extras,
                    )
                    plan_sha = bootstrap_stack.compute_bootstrap_plan_sha256(
                        preview,
                        profiles=profiles,
                        discover_keys=discover_keys,
                        preset_profile=preset_profile,
                        preset_lang=preset_lang,
                        enable_jellyfin_realtime_monitor=enable_jf_rt,
                        **preset_extras,
                    )
                    ctx_sha = hashlib.sha256(
                        json.dumps(
                            {
                                "env_sha256": ic._sha256_file(state.env_status_path),
                                "state_sha256": ic._sha256_file(state.state_output_path),
                                "config_sha256": _config_sha256(clean_cfg),
                                "config_dir": str(cfg_dir) if cfg_dir is not None else "",
                                "profiles": sorted(profiles),
                                "discover_keys": bool(discover_keys),
                                "preset_profile": preset_profile,
                                "preset_lang": preset_lang,
                                "enable_jellyfin_realtime_monitor": enable_jf_rt,
                                **preset_extras,
                                "ports": ports,
                                "plan_sha256": plan_sha,
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest()
                    return {
                        "env_map": env_map,
                        "ports": ports,
                        "profiles": profiles,
                        "cfg_dir": cfg_dir,
                        "secret_vals": secret_vals,
                        "preview": preview,
                        "plan_sha": plan_sha,
                        "ctx_sha": ctx_sha,
                    }, None

                sess_key = self._session_key()

                if not is_apply:
                    ctx, err_resp = _prepare_ctx()
                    if err_resp is not None or ctx is None:
                        self._send_json(err_resp[0], err_resp[1])
                        return
                    payload = _format_bootstrap_response(
                        ctx["preview"],
                        profiles=ctx["profiles"],
                        discover_keys=discover_keys,
                        plan_sha256=ctx["plan_sha"],
                        ports=ctx["ports"],
                        lang=lang,
                        repo_root=state.repo_root,
                        secret_values=ctx["secret_vals"],
                    )
                    payload["apply_enabled"] = state.enable_apply
                    if state.enable_apply:
                        payload["nonce"] = state.issue_nonce(
                            session_key=sess_key,
                            action="bootstrap",
                            plan_sha256=ctx["plan_sha"],
                            config_sha256=ctx["ctx_sha"],
                        )
                        payload["expires_in_sec"] = int(state._nonce_ttl_sec)
                    else:
                        payload["nonce"] = ""
                        payload["expires_in_sec"] = 0
                    self._send_json(200, payload)
                    return

                # /api/bootstrap/apply — shared in-process mutex + cross-process flock
                if not state._mutation_lock.acquire(blocking=False):
                    self._send_json(409, {"error": "concurrent_mutation"})
                    return
                try:
                    try:
                        lock_ctx = ic._ApplyLock(ic.lock_path_for(state.state_output_path))
                        lock_ctx.__enter__()
                    except RuntimeError:
                        self._send_json(409, {"error": "concurrent_mutation"})
                        return
                    try:
                        ctx, err_resp = _prepare_ctx()
                        if err_resp is not None or ctx is None:
                            self._send_json(err_resp[0], err_resp[1])
                            return
                        req_plan_sha = str(body.get("plan_sha256") or "")
                        if req_plan_sha != ctx["plan_sha"]:
                            self._send_json(
                                409,
                                {
                                    "error": "plan_drift",
                                    "hint": (
                                        "Zustand oder Konfiguration hat sich seit der Vorschau geändert. Bitte Vorschau erneut laden."
                                        if lang == "de"
                                        else "Service state or configuration changed since preview. Re-run preview before applying."
                                    ),
                                },
                            )
                            return
                        ok_n, n_err = state.consume_nonce(
                            nonce=str(body.get("nonce") or ""),
                            session_key=sess_key,
                            action="bootstrap",
                            plan_sha256=ctx["plan_sha"],
                            config_sha256=ctx["ctx_sha"],
                        )
                        if not ok_n:
                            self._send_json(409, {"error": n_err})
                            return
                        backup_path = (
                            state.state_output_path.parent / "bootstrap-presets-backup.json"
                            if any_preset_enabled
                            else None
                        )
                        applied_report = bootstrap_stack.run_bootstrap(
                            ctx["env_map"],
                            apply=True,
                            use_loopback=True,
                            use_os_env=False,
                            service_ports=ctx["ports"],
                            force_internal_urls=True,
                            http_client=state._bootstrap_http_client,
                            profiles=ctx["profiles"],
                            discover_keys=discover_keys,
                            config_dir=ctx["cfg_dir"],
                            authorized_config_root=state.authorized_data_root,
                            save_discovered_env=False,
                            env_file_path=None,
                            http_timeout=state._bootstrap_timeout_sec,
                            preset_profile=preset_profile,
                            preset_lang=preset_lang,
                            preset_backup_file=backup_path,
                            enable_jellyfin_realtime_monitor=enable_jf_rt,
                            **preset_extras,
                        )
                        payload = _format_bootstrap_response(
                            applied_report,
                            profiles=ctx["profiles"],
                            discover_keys=discover_keys,
                            plan_sha256=ctx["plan_sha"],
                            ports=ctx["ports"],
                            lang=lang,
                            repo_root=state.repo_root,
                            secret_values=ctx["secret_vals"],
                        )
                        payload["applied"] = True
                        payload["partial_failure"] = not bool(applied_report.get("ok"))
                        payload["env_modified"] = False
                        self._send_json(200, payload)
                    finally:
                        lock_ctx.__exit__(None, None, None)
                finally:
                    state._mutation_lock.release()
                return

            self._send_json(404, {"error": "not_found"})

        def do_PUT(self) -> None:  # noqa: N802
            self._send_json(405, {"error": "read_only_panel"})

        def do_PATCH(self) -> None:  # noqa: N802
            self._send_json(405, {"error": "read_only_panel"})

        def do_DELETE(self) -> None:  # noqa: N802
            self._send_json(405, {"error": "read_only_panel"})

    return PanelHandler


def create_server(
    host: str,
    port: int,
    state: PanelState,
) -> ThreadingHTTPServer:
    """Create a loopback-only ThreadingHTTPServer instance."""
    clean_host = (host or "127.0.0.1").strip()
    if clean_host not in LOOPBACK_HOSTS:
        raise ValueError(f"Refusing non-loopback bind address {clean_host!r}; only 127.0.0.1 or ::1 are allowed.")
    server = ThreadingHTTPServer((clean_host, int(port)), _make_handler(state, int(port)))
    if port == 0:
        actual_port = int(server.server_address[1])
        server.RequestHandlerClass = _make_handler(state, actual_port)
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Loopback-only Blueprint Web Control Panel (read-only / plan-only by default).")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback bind address only (127.0.0.1 or ::1).")
    parser.add_argument("--port", type=int, default=8787, help="Loopback port (default: 8787).")
    parser.add_argument("--token-env", default="PANEL_AUTH_TOKEN", help="Env var holding a local auth token (>=16 chars). Generates ephemeral token when unset.")
    parser.add_argument("--enable-apply", action="store_true", help="Explicit opt-in: unlock locally authorized two-step Apply and Start (default OFF / read-only).")
    parser.add_argument("--authorized-data-root", type=Path, default=None, help="Optional server-fixed root directory that configured storage paths must stay within (default: <repo>/runtime).")
    args = parser.parse_args(argv)

    if args.host not in LOOPBACK_HOSTS:
        print(f"ERROR: Refusing non-loopback host {args.host!r}. Only 127.0.0.1 or ::1 allowed.", file=sys.stderr)
        return 2
    if not (1 <= args.port <= 65535):
        print("ERROR: --port must be between 1 and 65535.", file=sys.stderr)
        return 2

    env_token = os.getenv(args.token_env, "").strip()
    generated = False
    if env_token:
        if len(env_token) < MIN_TOKEN_LEN:
            print(f"ERROR: {args.token_env} must be at least {MIN_TOKEN_LEN} characters.", file=sys.stderr)
            return 2
        auth_token = env_token
    else:
        auth_token = secrets.token_urlsafe(32)
        generated = True

    state = PanelState(
        auth_token=auth_token,
        enable_apply=bool(args.enable_apply),
        authorized_data_root=args.authorized_data_root,
    )
    server = create_server(args.host, args.port, state)
    url_host = f"[{args.host}]" if ":" in args.host else args.host
    mode_txt = "AUTHORIZED LOCAL APPLY ENABLED" if args.enable_apply else "READ-ONLY / PLAN-ONLY"
    print(f"Blueprint Web Control Panel ({mode_txt}) listening on http://{url_host}:{args.port}", file=sys.stderr)
    if generated:
        print(f"One-time local session token (never logged or saved): {auth_token}", file=sys.stderr)
    else:
        print(f"Using local auth token from env var {args.token_env} (value withheld).", file=sys.stderr)
    print("Press Ctrl+C to stop.", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
