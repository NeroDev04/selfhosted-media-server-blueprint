"""Secret-safe HTTP client (Python stdlib) with retry/backoff and circuit breaker."""

from __future__ import annotations

import datetime
import email.utils
import json
import math
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional, Union

TRANSIENT_STATUS_CODES = frozenset({429, 502, 503, 504})
UNHEALTHY_AFTER_ERRORS = 3

RE_SECRET_QUERY = re.compile(
    r"((?:^|[\s?&,;'\"]))((?:api_key|apikey|token|password|secret|key|access_token)=)[^&\s'\",;]+",
    re.IGNORECASE,
)
RE_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]+", re.IGNORECASE)
RE_WEBHOOK_TOKEN = re.compile(r"(/api/webhooks/\d+/)[^\s?/'\"#]+")

JsonBody = Optional[Union[dict[str, Any], list[Any]]]


def sanitize_text(value: Any) -> str:
    """Mask query/log secrets, bearer tokens, and webhook tokens before logging."""
    text = str(value)
    text = RE_SECRET_QUERY.sub(r"\1\2***", text)
    text = RE_BEARER.sub(r"\1***", text)
    text = RE_WEBHOOK_TOKEN.sub(r"\1***", text)
    return text


def sanitize_url(url: str) -> str:
    """Mask secret parameters and webhook tokens in URLs."""
    return sanitize_text(url)


class ServiceHealth:
    """Tracks consecutive request errors per service with optional alert callback."""

    def __init__(
        self,
        services: tuple[str, ...],
        alert_threshold: int = 0,
        on_alert: Optional[Callable[[str, bool, int], Optional[bool]]] = None,
        recovery_sec: float = 60.0,
        max_alert_retries: int = 3,
        alert_retry_cooldown_sec: float = 60.0,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._local = threading.local()
        self.alert_threshold = max(0, int(alert_threshold))
        self.on_alert = on_alert
        self.recovery_sec = max(0.0, float(recovery_sec))
        self.max_alert_retries = max(1, int(max_alert_retries))
        self.alert_retry_cooldown_sec = max(0.0, float(alert_retry_cooldown_sec))
        self._time = time_fn
        self._state: dict[str, dict[str, Any]] = {
            name: {
                "consecutive_errors": 0,
                "healthy": True,
                "alerted": False,
                "recovery_pending": False,
                "alert_attempts": 0,
                "alert_retry_at": 0.0,
                "unhealthy_at": 0.0,
            }
            for name in services
        }

    def record(self, service: Optional[str], success: bool) -> None:
        if not service or service not in self._state:
            return
        if getattr(self._local, "in_alert", False):
            return
        now = self._time()
        alert_event: Optional[tuple[str, bool, int]] = None
        with self._lock:
            entry = self._state[service]
            if success:
                if entry["alerted"] or entry["recovery_pending"]:
                    if not entry["recovery_pending"]:
                        entry["recovery_pending"] = True
                        entry["alert_attempts"] = 0
                        entry["alert_retry_at"] = 0.0
                    if (
                        self.alert_threshold > 0
                        and entry["alert_attempts"] < self.max_alert_retries
                        and now >= entry["alert_retry_at"]
                    ):
                        alert_event = (service, True, 0)
                entry["consecutive_errors"] = 0
                entry["healthy"] = True
                entry["unhealthy_at"] = 0.0
            else:
                if entry["recovery_pending"] and not entry["alerted"]:
                    entry["recovery_pending"] = False
                    entry["alert_attempts"] = 0
                    entry["alert_retry_at"] = 0.0
                entry["consecutive_errors"] += 1
                errs = entry["consecutive_errors"]
                if errs >= UNHEALTHY_AFTER_ERRORS:
                    entry["healthy"] = False
                    entry["unhealthy_at"] = now
                if (
                    self.alert_threshold > 0
                    and errs >= self.alert_threshold
                    and not entry["alerted"]
                    and entry["alert_attempts"] < self.max_alert_retries
                    and now >= entry["alert_retry_at"]
                ):
                    alert_event = (service, False, errs)
        if alert_event and self.on_alert is not None:
            sent_ok = False
            self._local.in_alert = True
            try:
                res = self.on_alert(*alert_event)
                # Legacy callbacks returning None are treated as delivered.
                sent_ok = True if res is None else bool(res)
            except Exception:
                sent_ok = False
            finally:
                self._local.in_alert = False
            svc_name, is_recovery, _errs = alert_event
            with self._lock:
                entry = self._state[svc_name]
                if sent_ok:
                    if is_recovery:
                        entry["alerted"] = False
                        entry["recovery_pending"] = False
                    else:
                        entry["alerted"] = True
                        entry["recovery_pending"] = False
                    entry["alert_attempts"] = 0
                    entry["alert_retry_at"] = 0.0
                else:
                    entry["alert_attempts"] += 1
                    backoff = self.alert_retry_cooldown_sec * (2 ** min(3, entry["alert_attempts"] - 1))
                    entry["alert_retry_at"] = self._time() + backoff

    def is_healthy(self, service: Optional[str]) -> bool:
        if not service or service not in self._state:
            return True
        with self._lock:
            entry = self._state[service]
            if entry["healthy"]:
                return True
            if self.recovery_sec > 0.0 and (self._time() - entry["unhealthy_at"]) >= self.recovery_sec:
                entry["healthy"] = True
                entry["consecutive_errors"] = max(0, UNHEALTHY_AFTER_ERRORS - 1)
                return True
            return False

    def all_healthy(self, *services: str) -> bool:
        return all(self.is_healthy(s) for s in services)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP redirects so credentials/API keys are never forwarded."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_NO_REDIRECT_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler)


def parse_retry_after(
    raw_header: Any,
    *,
    default: float,
    min_sec: float = 0.0,
    max_sec: float = 15.0,
    body_retry_after: Any = None,
) -> float:
    """Parse numeric or HTTP-date Retry-After header (and optional JSON body retry_after), clamped safely."""
    candidates: list[float] = []
    for raw in (raw_header, body_retry_after):
        if raw is None or isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            val = float(raw)
            if math.isfinite(val):
                candidates.append(val)
            continue
        text = str(raw).strip()
        if not text:
            continue
        try:
            val = float(text)
            if math.isfinite(val):
                candidates.append(val)
                continue
        except ValueError:
            pass
        try:
            dt = email.utils.parsedate_to_datetime(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            delta = (dt - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
            if math.isfinite(delta):
                candidates.append(delta)
        except (TypeError, ValueError, OverflowError):
            continue
    chosen = max(candidates) if candidates else default
    if not math.isfinite(chosen):
        chosen = default
    return max(min_sec, min(chosen, max_sec))


def header_get_ci(headers: Any, name: str) -> Any:
    """Case-insensitive header lookup across HTTPMessage, dict, or generic mappings."""
    if headers is None:
        return None
    target = name.lower()
    if hasattr(headers, "items"):
        try:
            for k, v in headers.items():
                if str(k).lower() == target:
                    return v
        except Exception:
            pass
    if hasattr(headers, "get"):
        try:
            val = headers.get(name)
            if val is not None:
                return val
            return headers.get(target)
        except Exception:
            return None
    return None


def extract_http_retry_after(
    exc: Any,
    *,
    default: float = 5.0,
    min_sec: float = 1.0,
    max_sec: float = 60.0,
) -> float:
    """Extract clamped retry-after seconds from an HTTPError's headers (case-insensitive) and JSON body."""
    raw_ra = header_get_ci(getattr(exc, "headers", None), "Retry-After")
    body_ra = None
    try:
        raw_body = exc.read(4096).decode("utf-8", errors="ignore")
        parsed_body = json.loads(raw_body) if raw_body.strip() else None
        if isinstance(parsed_body, dict):
            body_ra = parsed_body.get("retry_after")
    except Exception:
        body_ra = None
    return parse_retry_after(
        raw_ra,
        default=default,
        min_sec=min_sec,
        max_sec=max_sec,
        body_retry_after=body_ra,
    )


def _classify_safe_http_error_detail(status: int, raw_body: bytes) -> str:
    """Map up to 4 KiB of an HTTP error body to constant, secret-free validation causes.

    Never echoes raw upstream bodies (some upstream apps embed query/API keys in error text).
    """
    if status == 401:
        return "authentication rejected"
    if not raw_body:
        return ""
    low = raw_body[:4096].decode("utf-8", errors="ignore").lower()
    if any(p in low for p in ("hostname verification failed", "host_whitelist", "access denied for host")):
        return "SABnzbd host_whitelist rejected hostname 'sabnzbd'"
    if any(p in low for p in ("is not writable", "not writable", "read-only file system", "access to the path", "permission denied")):
        return "folder is not writable by container user"
    if "category" in low and any(p in low for p in ("does not exist", "invalid", "not found", "missing")):
        return "configured category missing in download client"
    if any(p in low for p in ("unable to connect to sabnzbd", "test was aborted due to an exception", "connection refused")):
        return "connection test failed (verify SABnzbd host_whitelist, URL, and API key)"
    if any(p in low for p in ("already been taken", "already exists")):
        return "already exists"
    if any(p in low for p in ("invalid api key", "invalid apikey", "unauthorized")):
        return "authentication rejected"
    return ""


class HttpClient:
    """Minimal JSON HTTP client using stdlib urllib with bounded retries."""

    def __init__(
        self,
        *,
        user_agent: str = "mediaserver-template/1.0",
        health: Optional[ServiceHealth] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.user_agent = user_agent
        self.health = health or ServiceHealth(())
        self._sleep = sleep_fn

    def request(
        self,
        method: str,
        url: str,
        headers: Optional[dict[str, str]] = None,
        data: JsonBody = None,
        *,
        form_data: Optional[dict[str, str]] = None,
        timeout: float = 6.0,
        service: Optional[str] = None,
        max_retries: int = 2,
        backoff_base: float = 0.4,
        backoff_max: float = 4.0,
        allow_redirects: bool = False,
        disable_proxy: bool = True,
    ) -> tuple[Optional[int], Any, Optional[str]]:
        """Execute an HTTP request and return (status_code, parsed_json_or_none, sanitized_error)."""
        method_u = method.upper()
        req_headers = {"User-Agent": self.user_agent}
        if headers:
            req_headers.update(headers)

        body: Optional[bytes] = None
        if method_u in ("POST", "PUT", "PATCH"):
            if form_data is not None:
                req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
                body = urllib.parse.urlencode(form_data).encode("utf-8")
            else:
                req_headers.setdefault("Content-Type", "application/json")
                body = json.dumps(data if data is not None else {}).encode("utf-8")

        idempotent = method_u in ("GET", "HEAD")

        def backoff(attempt: int) -> float:
            return min(backoff_max, backoff_base * (2 ** attempt)) + random.uniform(0.05, 0.2)

        for attempt in range(max_retries + 1):
            req = urllib.request.Request(url, data=body, headers=req_headers, method=method_u)
            try:
                if disable_proxy:
                    open_fn = _NO_PROXY_OPENER.open if allow_redirects else _NO_REDIRECT_NO_PROXY_OPENER.open
                else:
                    open_fn = urllib.request.urlopen if allow_redirects else _NO_REDIRECT_OPENER.open
                with open_fn(req, timeout=timeout) as resp:
                    status = int(resp.status)
                    raw = resp.read().decode("utf-8", errors="replace") if method_u != "HEAD" else ""
            except urllib.error.HTTPError as exc:
                retry_delay: Optional[float] = None
                try:
                    status = int(exc.code)
                    retryable = status in TRANSIENT_STATUS_CODES and (idempotent or status == 429)
                    if retryable and attempt < max_retries:
                        delay = backoff(attempt)
                        ra = exc.headers.get("Retry-After") if exc.headers else None
                        retry_delay = parse_retry_after(ra, default=delay, min_sec=0.0, max_sec=15.0)
                    else:
                        if status != 404:
                            self.health.record(service, False)
                        raw_err = b""
                        try:
                            raw_err = exc.read(4096)
                        except Exception:
                            raw_err = b""
                        cause = _classify_safe_http_error_detail(status, raw_err)
                        msg = f"HTTP {status} for {sanitize_url(url)}"
                        if cause:
                            msg = f"{msg} ({cause})"
                        return status, None, msg
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                if retry_delay is not None:
                    self._sleep(retry_delay)
                    continue
            except Exception as exc:
                if idempotent and attempt < max_retries:
                    self._sleep(backoff(attempt))
                    continue
                self.health.record(service, False)
                return None, None, f"{type(exc).__name__}: {sanitize_text(exc)}"

            if method_u == "HEAD" or not raw.strip():
                self.health.record(service, True)
                return status, None, None
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                self.health.record(service, False)
                return status, None, f"Invalid JSON ({sanitize_text(exc)})"
            self.health.record(service, True)
            return status, parsed, None

        return None, None, f"Request failed for {sanitize_url(url)}"

    def request_raw(
        self,
        method: str,
        url: str,
        headers: Optional[dict[str, str]] = None,
        *,
        timeout: float = 6.0,
        allow_redirects: bool = False,
        disable_proxy: bool = True,
        max_bytes: int = 16384,
    ) -> tuple[Optional[int], str, str, Optional[str]]:
        """Execute a bounded read-only HTTP request returning (status, content_type, body_text, error)."""
        method_u = method.upper()
        req_headers = {"User-Agent": self.user_agent}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers, method=method_u)
        try:
            if disable_proxy:
                open_fn = _NO_PROXY_OPENER.open if allow_redirects else _NO_REDIRECT_NO_PROXY_OPENER.open
            else:
                open_fn = urllib.request.urlopen if allow_redirects else _NO_REDIRECT_OPENER.open
            with open_fn(req, timeout=timeout) as resp:
                status = int(resp.status)
                ctype = str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                raw = resp.read(max_bytes).decode("utf-8", errors="replace") if method_u != "HEAD" else ""
                return status, ctype, raw, None
        except urllib.error.HTTPError as exc:
            try:
                status = int(exc.code)
                return status, "", "", f"HTTP {status} for {sanitize_url(url)}"
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except Exception as exc:
            return None, "", "", f"{type(exc).__name__}: {sanitize_text(exc)}"

    def get_json(
        self,
        url: str,
        headers: Optional[dict[str, str]] = None,
        *,
        timeout: float = 6.0,
        service: Optional[str] = None,
        max_retries: int = 2,
    ) -> Any:
        status, payload, err = self.request(
            "GET", url, headers=headers, timeout=timeout, service=service, max_retries=max_retries
        )
        if err is not None or status is None or status >= 400:
            raise RuntimeError(err or f"HTTP {status}")
        return payload
