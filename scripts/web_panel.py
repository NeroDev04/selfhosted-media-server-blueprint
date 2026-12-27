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
  - ZERO mutating routes: no apply, start, stop, delete, update, shell, or raw
    Docker socket access.
"""

from __future__ import annotations

import argparse
import hmac
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any
import urllib.parse

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from toolkit import installer_core as ic  # noqa: E402
from toolkit import installer_i18n as i18n  # noqa: E402
from toolkit.http_client import sanitize_text  # noqa: E402

REPO_ROOT = SCRIPTS_DIR.parent
STATIC_DIR = SCRIPTS_DIR / "web_panel_static"

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
MAX_REQUEST_BYTES = 64 * 1024
SESSION_TTL_SEC = 8 * 3600
LOGIN_MAX_FAILURES = 10
LOGIN_WINDOW_SEC = 60.0
MIN_TOKEN_LEN = 16
SESSION_COOKIE_NAME = "bp_panel_session"
MODE_LABEL = "read_only_plan_only"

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
        "id": "phase2_apply_start",
        "en": "Locally authorized apply & readiness-gated stack start (explicit confirmations, separate from this read-only preview).",
        "de": "Lokal autorisiertes Anwenden & readiness-geprüfter Stack-Start (explizite Bestätigungen, getrennt von dieser Read-only-Vorschau).",
    },
    {
        "id": "phase2_api_linking",
        "en": "Optional local API wiring via the existing scripts/bootstrap_stack.py helper (dry-run preview first, zero secret echoing).",
        "de": "Optionale lokale API-Verdrahtung über das bestehende scripts/bootstrap_stack.py (zuerst Dry-run-Vorschau, keine Secret-Ausgabe).",
    },
    {
        "id": "phase3_ops",
        "en": "Future read-only health/backup digest views without exposing raw Docker socket access.",
        "de": "Künftige Read-only-Übersichten für Gesundheit/Backups ohne direkten Docker-Socket-Zugriff.",
    },
)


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
    return _redact_obj(plan, repo_root)


class PanelState:
    """In-memory session, rate-limit, and cached schema state (zero disk persistence)."""

    def __init__(
        self,
        *,
        auth_token: str,
        repo_root: Path = REPO_ROOT,
        static_dir: Path = STATIC_DIR,
        schema_path: Path = ic.DEFAULT_SCHEMA_PATH,
        env_status_path: Path | None = None,
        prereq_fn: Any = ic.check_prerequisites,
    ) -> None:
        if len(auth_token) < MIN_TOKEN_LEN:
            raise ValueError(f"Panel auth token must be at least {MIN_TOKEN_LEN} characters.")
        self._auth_token = auth_token
        self.repo_root = repo_root
        self.static_dir = static_dir
        self.schema = ic.load_schema(schema_path)
        self.env_status_path = env_status_path if env_status_path is not None else (repo_root / ".env")
        self._prereq_fn = prereq_fn
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[str, float]] = {}  # sid -> (csrf_token, expires_at)
        self._login_failures: list[float] = []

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
        return _sanitize_status_report(raw, env_path=self.env_status_path, schema=self.schema, repo_root=self.repo_root), raw["host"]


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

            if path in STATIC_ALLOWLIST:
                fname, ctype = STATIC_ALLOWLIST[path]
                target = (state.static_dir / fname).resolve()
                if state.static_dir.resolve() not in target.parents or not target.is_file():
                    self._send_json(404, {"error": "not_found"})
                    return
                self._send_bytes(200, ctype, target.read_bytes())
                return

            if path == "/api/health":
                self._send_json(200, {"ok": True, "mode": MODE_LABEL})
                return

            if path == "/api/auth/session":
                sid = self._cookie_sid()
                csrf = state.get_session_csrf(sid)
                self._send_json(
                    200,
                    {"authenticated": csrf is not None, "csrf_token": csrf or "", "mode": MODE_LABEL},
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
                        "mode": MODE_LABEL,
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
                    {"authenticated": True, "csrf_token": csrf, "mode": MODE_LABEL},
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
    parser = argparse.ArgumentParser(description="Loopback-only read-only / plan-only Blueprint Web Control Panel.")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback bind address only (127.0.0.1 or ::1).")
    parser.add_argument("--port", type=int, default=8787, help="Loopback port (default: 8787).")
    parser.add_argument("--token-env", default="PANEL_AUTH_TOKEN", help="Env var holding a local auth token (>=16 chars). Generates ephemeral token when unset.")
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

    state = PanelState(auth_token=auth_token)
    server = create_server(args.host, args.port, state)
    url_host = f"[{args.host}]" if ":" in args.host else args.host
    print(f"Blueprint Web Control Panel (READ-ONLY / PLAN-ONLY) listening on http://{url_host}:{args.port}", file=sys.stderr)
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
