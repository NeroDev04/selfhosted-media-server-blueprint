#!/usr/bin/env python3
"""Optional local API bootstrap helper for Self-Hosted Media Server Blueprint.

Automates repetitive post-start wiring using API keys you already placed
LOCALLY in .env:
  - Radarr / Sonarr root folders (/data/media/movies, /data/media/tv)
  - Protection tags (e.g. keep, favorite, protected)
  - SABnzbd download client link (NO Usenet server or indexer configuration!)
  - Jellyfin notification connection for library refreshes on import

Safety guarantees:
  - Dry-run by default (reads state and outputs planned actions only).
  - Mutating POST calls require explicit --apply.
  - Never echoes, logs, or writes API keys, passwords, or tokens.
  - Never configures indexers, Usenet servers, or public access.
  - Idempotent: existing root folders, tags, clients, and connections are skipped.
  - Per-service failure isolation: errors in one app do not crash checks for others.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any
import urllib.parse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from toolkit.http_client import HttpClient, sanitize_text  # noqa: E402


def load_env_file(path: Path) -> dict[str, str]:
    """Read key=value entries from a local .env file without modifying os.environ."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        clean_k = k.strip()
        clean_v = v.strip().strip('"').strip("'")
        if clean_k:
            values[clean_k] = clean_v
    return values


def _parse_host_port(url: str, default_host: str, default_port: int) -> tuple[str, int, bool]:
    raw = url.strip() or f"http://{default_host}:{default_port}"
    parsed = urllib.parse.urlparse(raw if "://" in raw else f"http://{raw}")
    use_ssl = parsed.scheme.lower() == "https"
    host = parsed.hostname or default_host
    port = parsed.port or (443 if use_ssl else default_port)
    return host, port, use_ssl


def _arr_fields(mapping: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"name": k, "value": v} for k, v in mapping.items()]


def _build_sab_payload(
    *,
    app: str,
    name: str,
    host: str,
    port: int,
    use_ssl: bool,
    api_key: str,
    category: str,
) -> dict[str, Any]:
    cat_field = "movieCategory" if app == "radarr" else "tvCategory"
    return {
        "enable": True,
        "protocol": "usenet",
        "priority": 1,
        "removeCompletedDownloads": False,
        "removeFailedDownloads": False,
        "name": name,
        "implementation": "Sabnzbd",
        "configContract": "SabnzbdSettings",
        "fields": _arr_fields(
            {
                "host": host,
                "port": port,
                "useSsl": use_ssl,
                "urlBase": "",
                "apiKey": api_key,
                "username": "",
                "password": "",
                cat_field: category,
            }
        ),
        "tags": [],
    }


def _build_jellyfin_payload(
    *,
    name: str,
    host: str,
    port: int,
    use_ssl: bool,
    api_key: str,
) -> dict[str, Any]:
    return {
        "name": name,
        "implementation": "MediaBrowser",
        "configContract": "MediaBrowserSettings",
        "onGrab": False,
        "onDownload": True,
        "onUpgrade": True,
        "onRename": True,
        "onMovieDelete": True,
        "onMovieFileDelete": True,
        "onSeriesDelete": True,
        "onEpisodeFileDelete": True,
        "onHealthIssue": False,
        "onApplicationUpdate": False,
        "fields": _arr_fields(
            {
                "host": host,
                "port": port,
                "useSsl": use_ssl,
                "urlBase": "",
                "apiKey": api_key,
                "notify": False,
                "updateLibrary": True,
            }
        ),
        "tags": [],
    }


def _plan_and_apply_arr(
    *,
    app: str,
    base_url: str,
    api_key: str,
    root_folder: str,
    sab_url: str,
    sab_key: str,
    sab_category: str,
    jellyfin_url: str,
    jellyfin_key: str,
    protection_tags: list[str],
    apply: bool,
    client: HttpClient,
    timeout: float = 8.0,
) -> tuple[list[dict[str, Any]], list[str]]:
    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    base = base_url.rstrip("/")
    headers = {"X-Api-Key": api_key, "Content-Type": "application/json"}

    def _record(kind: str, target: str, status: str, detail: str = "") -> None:
        entry: dict[str, Any] = {"service": app, "kind": kind, "target": target, "status": status}
        if detail:
            entry["detail"] = sanitize_text(detail)
        actions.append(entry)

    def _get_list(path: str, label: str) -> list[dict[str, Any]] | None:
        st, body, err = client.request("GET", f"{base}{path}", headers=headers, timeout=timeout, service=app, max_retries=0)
        if err is not None or st is None or st >= 400 or not isinstance(body, list):
            errors.append(f"{app}: failed reading {label} ({sanitize_text(err or f'HTTP {st}')})")
            return None
        return body

    def _post(path: str, payload: dict[str, Any], kind: str, target: str) -> None:
        if not apply:
            _record(kind, target, "planned")
            return
        st, _, err = client.request(
            "POST", f"{base}{path}", headers=headers, data=payload, timeout=timeout, service=app, max_retries=0
        )
        if err is not None or st is None or st >= 400:
            msg = sanitize_text(err or f"HTTP {st}")
            errors.append(f"{app}: failed creating {kind} '{target}' ({msg})")
            _record(kind, target, "error", msg)
        else:
            _record(kind, target, "created")

    # 1. Root folder
    roots = _get_list("/api/v3/rootfolder", "root folders")
    if roots is not None:
        existing_paths = {str(r.get("path", "")).rstrip("/") for r in roots if isinstance(r, dict)}
        if root_folder.rstrip("/") in existing_paths:
            _record("root_folder", root_folder, "exists")
        else:
            _post("/api/v3/rootfolder", {"path": root_folder}, "root_folder", root_folder)

    # 2. Protection tags
    tags = _get_list("/api/v3/tag", "tags")
    if tags is not None:
        existing_tags = {str(t.get("label", "")).strip().lower() for t in tags if isinstance(t, dict)}
        for tag in protection_tags:
            clean = tag.strip().lower()
            if not clean:
                continue
            if clean in existing_tags:
                _record("tag", clean, "exists")
            else:
                _post("/api/v3/tag", {"label": clean}, "tag", clean)

    # 3. SABnzbd download client (no Usenet servers or indexers!)
    clients = _get_list("/api/v3/downloadclient", "download clients")
    if clients is not None:
        has_sab = any(
            isinstance(c, dict) and str(c.get("implementation", "")).lower() == "sabnzbd"
            for c in clients
        )
        if has_sab:
            _record("download_client", "SABnzbd", "exists")
        elif not sab_key:
            _record("download_client", "SABnzbd", "skipped", "SABNZBD_API_KEY not set")
        else:
            host, port, use_ssl = _parse_host_port(sab_url, "sabnzbd", 8080)
            payload = _build_sab_payload(
                app=app,
                name="SABnzbd",
                host=host,
                port=port,
                use_ssl=use_ssl,
                api_key=sab_key,
                category=sab_category,
            )
            _post("/api/v3/downloadclient", payload, "download_client", "SABnzbd")

    # 4. Jellyfin notification connection
    notifs = _get_list("/api/v3/notification", "notifications")
    if notifs is not None:
        has_jf = any(
            isinstance(n, dict) and str(n.get("implementation", "")).lower() == "mediabrowser"
            for n in notifs
        )
        if has_jf:
            _record("notification", "Jellyfin", "exists")
        elif not jellyfin_key:
            _record("notification", "Jellyfin", "skipped", "JELLYFIN_API_KEY not set")
        else:
            host, port, use_ssl = _parse_host_port(jellyfin_url, "jellyfin", 8096)
            payload = _build_jellyfin_payload(
                name="Jellyfin",
                host=host,
                port=port,
                use_ssl=use_ssl,
                api_key=jellyfin_key,
            )
            _post("/api/v3/notification", payload, "notification", "Jellyfin")

    return actions, errors


def run_bootstrap(
    env: dict[str, str],
    *,
    apply: bool = False,
    movies_root: str = "/data/media/movies",
    tv_root: str = "/data/media/tv",
    movies_category: str = "movies",
    tv_category: str = "tv",
    tags: list[str] | None = None,
    use_loopback: bool = False,
    http_client: HttpClient | None = None,
) -> dict[str, Any]:
    """Inspect or apply idempotent local API wiring across configured ARR apps."""
    client = http_client or HttpClient(user_agent="mediaserver-bootstrap/1.0")
    tag_list = tags if tags is not None else ["keep", "favorite", "protected"]

    def _val(key: str) -> str:
        return (os.getenv(key) or env.get(key) or "").strip()

    def _app_url(key: str, port: int) -> str:
        return f"http://127.0.0.1:{port}" if use_loopback else _val(key)

    sab_url = _val("SABNZBD_URL") or "http://sabnzbd:8080"
    sab_key = _val("SABNZBD_API_KEY")
    jf_url = _val("JELLYFIN_URL") or "http://jellyfin:8096"
    jf_key = _val("JELLYFIN_API_KEY")

    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    configured: list[str] = []

    for app, key_prefix, default_port, root_path, category in (
        ("radarr", "RADARR", 7878, movies_root, movies_category),
        ("sonarr", "SONARR", 8989, tv_root, tv_category),
    ):
        url = _app_url(f"{key_prefix}_URL", default_port)
        api_key = _val(f"{key_prefix}_API_KEY")
        if not (url and api_key):
            actions.append(
                {
                    "service": app,
                    "kind": "service",
                    "target": app,
                    "status": "skipped",
                    "detail": f"{key_prefix}_URL or {key_prefix}_API_KEY not set",
                }
            )
            continue
        configured.append(app)
        try:
            a, e = _plan_and_apply_arr(
                app=app,
                base_url=url,
                api_key=api_key,
                root_folder=root_path,
                sab_url=sab_url,
                sab_key=sab_key,
                sab_category=category,
                jellyfin_url=jf_url,
                jellyfin_key=jf_key,
                protection_tags=tag_list,
                apply=apply,
                client=client,
            )
            actions.extend(a)
            errors.extend(e)
        except Exception as exc:  # isolate unexpected failure per app
            errors.append(f"{app}: {type(exc).__name__}")

    return {
        "ok": len(errors) == 0,
        "dry_run": not apply,
        "configured_services": configured,
        "actions": actions,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Optional local API bootstrap helper (dry-run by default).")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--dry-run", action="store_true", help="Inspect and print planned changes only (default).")
    parser.add_argument("--apply", action="store_true", help="Apply missing root folders, tags, clients, and notifications.")
    parser.add_argument("--loopback", action="store_true", help="Connect to Radarr/Sonarr on http://127.0.0.1:<port> from host.")
    parser.add_argument("--movies-root", default="/data/media/movies")
    parser.add_argument("--tv-root", default="/data/media/tv")
    parser.add_argument("--movies-category", default="movies")
    parser.add_argument("--tv-category", default="tv")
    parser.add_argument("--tags", default="keep,favorite,protected", help="Comma-separated protection tags.")
    args = parser.parse_args(argv)

    apply_mode = bool(args.apply and not args.dry_run)
    env_vals = load_env_file(args.env_file)
    tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    report = run_bootstrap(
        env_vals,
        apply=apply_mode,
        movies_root=args.movies_root,
        tv_root=args.tv_root,
        movies_category=args.movies_category,
        tv_category=args.tv_category,
        tags=tags,
        use_loopback=args.loopback,
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
