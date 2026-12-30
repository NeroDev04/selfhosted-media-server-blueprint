#!/usr/bin/env python3
"""Optional idempotent local API bootstrap helper (v2) for Self-Hosted Media Server Blueprint.

Automates repetitive post-start wiring strictly for selected Compose profiles:
  - Radarr / Sonarr root folders (/data/media/movies, /data/media/tv)
  - Protection tags (e.g. keep, favorite, protected)
  - SABnzbd download client link (NO Usenet servers or indexers!)
  - Jellyfin notification connection for library refreshes on import
  - Prowlarr -> Radarr / Sonarr app connections (NO indexers or trackers!)
  - Honest guided next steps for Seerr & Bazarr (no unverified auto-mutations)

Safety guarantees:
  - Dry-run by default (reads state and outputs planned actions only).
  - Non-interactive --apply requires explicit --yes (interactive TTY asks y/N, default NO).
  - Optional --discover-keys (default OFF) reads service-generated API keys strictly
    inside an explicitly selected CONFIG_DIR with full O_NOFOLLOW path-chain checks,
    regular-file/ownership/permission/size checks, and DTD/entity-rejected XML parsing.
  - Existing manual .env / environment keys ALWAYS win and are never rotated/overwritten.
  - Zero secret values printed, logged, or returned in JSON/state/plan/CLI argv.
  - No HTTP redirects (allow_redirects=False), no external hosts/SSRF, no shell calls.
  - Refuses to run when the installer recovery journal reports install_in_progress=true.
  - Never configures indexers, Usenet servers, passwords, auth toggles, or public access.
  - Idempotent: existing root folders, tags, clients, notifications, and apps are skipped.
  - Per-service failure isolation: errors in one app do not crash checks for others.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any
import urllib.parse
import xml.etree.ElementTree as ET

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from toolkit import bootstrap_presets as bp  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402
from toolkit.http_client import HttpClient, sanitize_text  # noqa: E402
from toolkit.sync_clients import summarize_library_realtime_monitoring  # noqa: E402

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
INTERNAL_SERVICE_HOSTS = frozenset({"radarr", "sonarr", "prowlarr", "sabnzbd", "jellyfin", "seerr", "bazarr"})
MAX_CONFIG_FILE_BYTES = 1024 * 1024
VALID_API_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
UNSAFE_XML_DTD_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
UNSAFE_URL_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

DEFAULT_RADARR_CATEGORIES = [2000, 2010, 2020, 2030, 2040, 2045, 2050, 2060]
DEFAULT_SONARR_CATEGORIES = [5000, 5010, 5020, 5030, 5040, 5045, 5050, 5090]
# Verified live on lscr.io/linuxserver/prowlarr:3.2.1.5871-ls174 (/api/v1/applications/schema).
OPT_IN_SONARR_ANIME_CATEGORIES = [5070]

DEFAULT_SERVICE_PORTS: dict[str, int] = {
    "jellyfin": 8096,
    "radarr": 7878,
    "sonarr": 8989,
    "prowlarr": 9696,
    "sabnzbd": 8080,
    "bazarr": 6767,
}
PORT_ENV_KEYS: dict[str, str] = {
    "jellyfin": "JELLYFIN_PORT",
    "radarr": "RADARR_PORT",
    "sonarr": "SONARR_PORT",
    "prowlarr": "PROWLARR_PORT",
    "sabnzbd": "SABNZBD_PORT",
    "bazarr": "BAZARR_PORT",
}

HINT_TEXT: dict[str, dict[str, str]] = {
    "en": {
        "auth_failed": "Authentication rejected (401/403). Verify the service API key in local .env or enable key discovery from CONFIG_DIR.",
        "unwritable": "Folder is not writable by the container user (common under rootless Docker with PUID>0). Verify ownership safely (see FIRST_RUN.md; never chmod 777).",
        "host_whitelist": "SABnzbd rejected hostname 'sabnzbd' (403/400). In SABnzbd Config -> Special -> host_whitelist, add 'sabnzbd' locally (keep host checking ON).",
        "category_missing": "Download category missing in SABnzbd. Create matching categories (e.g. 'movies', 'tv') under Config -> Categories.",
        "permission_denied": "Host permission denied reading service config (often rootless Docker subuid mapping). Enter API keys locally in 0600 .env (never chmod 777).",
        "timeout": "Request timed out. Verify the container is running and healthy (`python3 scripts/install.py --doctor`).",
        "unreachable": "Service not reachable on loopback. Start the selected stack first and wait until containers are healthy.",
        "redirect_blocked": "HTTP redirect blocked for credential safety. Verify the local service base URL and reverse-proxy settings.",
        "missing_key": "API key missing. Set it locally in .env or opt into safe local key discovery from authorized CONFIG_DIR (Jellyfin keys are created manually).",
        "path_blocked": "CONFIG_DIR rejected by symlink or authorized-root safety check. Verify local paths without symlinks.",
        "recovery_incomplete": "Installer recovery state is incomplete/invalid. Run `python3 scripts/install.py --doctor` first.",
        "error": "Inspect service health and logs locally (`python3 scripts/install.py --doctor`).",
    },
    "de": {
        "auth_failed": "Authentifizierung abgelehnt (401/403). API-Key lokal in .env prüfen oder sichere Key-Erkennung aus CONFIG_DIR aktivieren.",
        "unwritable": "Ordner ist für den Container-Benutzer nicht beschreibbar (häufig bei rootless Docker mit PUID>0). Besitz sicher prüfen (siehe FIRST_RUN.md; niemals chmod 777).",
        "host_whitelist": "SABnzbd hat den Hostnamen 'sabnzbd' abgelehnt (403/400). Lokal unter Config -> Special -> host_whitelist 'sabnzbd' ergänzen (Host-Prüfung aktiv lassen).",
        "category_missing": "Download-Kategorie fehlt in SABnzbd. Passende Kategorien (z. B. 'movies', 'tv') unter Config -> Categories anlegen.",
        "permission_denied": "Leserechte auf Host-Konfigurationsdatei verweigert (häufig rootless Docker subuid-Mapping). API-Keys lokal in 0600-.env eintragen (niemals chmod 777).",
        "timeout": "Zeitüberschreitung. Prüfen, ob der Container läuft und healthy ist (`python3 scripts/install.py --doctor`).",
        "unreachable": "Dienst auf Loopback nicht erreichbar. Zuerst den gewählten Stack starten und warten, bis die Container healthy sind.",
        "redirect_blocked": "HTTP-Weiterleitung zum Schutz von Zugangsdaten blockiert. Lokale Dienst-URL und Proxy-Einstellungen prüfen.",
        "missing_key": "API-Key fehlt. Lokal in .env eintragen oder sichere Key-Erkennung aus autorisiertem CONFIG_DIR aktivieren (Jellyfin-Keys manuell anlegen).",
        "path_blocked": "CONFIG_DIR durch Symlink- oder Root-Sicherheitsprüfung abgelehnt. Lokale Pfade ohne Symlinks prüfen.",
        "recovery_incomplete": "Installer-Recovery-Zustand ist unvollständig/ungültig. Zuerst `python3 scripts/install.py --doctor` ausführen.",
        "error": "Dienst-Status und Logs lokal prüfen (`python3 scripts/install.py --doctor`).",
    },
}

KEY_FILE_SPECS: dict[str, tuple[str, str, str, str]] = {
    # env_key: (subdir, filename, kind, service)
    "RADARR_API_KEY": ("radarr", "config.xml", "xml", "radarr"),
    "SONARR_API_KEY": ("sonarr", "config.xml", "xml", "sonarr"),
    "PROWLARR_API_KEY": ("prowlarr", "config.xml", "xml", "prowlarr"),
    "SABNZBD_API_KEY": ("sabnzbd", "sabnzbd.ini", "ini", "sabnzbd"),
    "BAZARR_API_KEY": ("bazarr/config", "config.yaml", "yaml_auth", "bazarr"),
}

_MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "title": "=== Blueprint Local API Bootstrap (v2) ===",
        "mode_dry": "Mode:             DRY-RUN (no changes applied)",
        "mode_apply": "Mode:             APPLY",
        "discovered": "Discovered keys:  {count} local key name(s) kept strictly in memory (values hidden)",
        "saved_env": "Saved to .env:    {count} newly discovered key(s) written (mode 0600, existing untouched)",
        "preset_info": "First-run preset: {profile} (locale: {lang}; defaults only, existing custom values preserved)",
        "preset_backup": "Preset backup:    saved non-secret pre-write snapshot (mode 0600)",
        "actions": "\nActions:",
        "warnings": "\nWarnings:",
        "errors": "\nErrors:",
        "next_steps": "\nNext Steps:",
        "confirm_apply": "Apply the planned local API links above? [y/N]: ",
        "aborted": "Aborted. No API changes were made.",
        "err_yes": "Non-interactive --apply requires --yes after reviewing --dry-run output.",
        "err_recovery": "Blocked: installer recovery journal reports incomplete/invalid state. Run `python3 scripts/install.py --doctor` first.",
        "seerr_manual": "Seerr requires personal owner sign-in via Jellyfin first; complete the Seerr wizard locally and add Radarr/Sonarr there (see SERVICE_SETUP.md; no automated mutation performed).",
        "bazarr_manual": "Bazarr stays manual by default (see SERVICE_SETUP.md for language/score/provider checklist, or opt in via --bazarr-link to wire Radarr/Sonarr only with 0 providers).",
        "maintainerr_manual": "Maintainerr deletion rules are never auto-created; review forceSeerr, arrAction, and visibleOnHome=false locally (see SERVICE_SETUP.md).",
        "sab_whitelist_missing": "SABnzbd host_whitelist does not include '{host}'. Add '{host}' under SABnzbd Config -> Special -> host_whitelist (keep host checking ON, never '*'), or opt in via --sab-allow-internal-host / --preset conservative (fresh SABnzbd also needs 'movies'/'tv' categories).",
        "jellyfin_manual": "Jellyfin API key missing: finish Jellyfin's personal first-run wizard and create an API key locally in Dashboard -> API Keys (or pass JELLYFIN_API_KEY in .env).",
        "jellyfin_realtime_note": "One or more Jellyfin movies/tvshows libraries have EnableRealtimeMonitor=false (imports stay hidden until the 12h scan even after Media/Updated 204). Enable it for local drives (or opt in via --enable-jellyfin-realtime-monitor --apply); on NFS/SMB keep manual scan or 12h fallback.",
        "jellyfin_library_missing_note": "Create Jellyfin movies/tvshows libraries in Dashboard -> Libraries with Real-time monitoring enabled for local drives (NFS/SMB: use manual scan or 12h fallback).",
        "prowlarr_indexers_note": "Zero indexers or Usenet servers are configured automatically; add only your own authorized sources locally.",
    },
    "de": {
        "title": "=== Blueprint Lokale API-Verdrahtung (v2) ===",
        "mode_dry": "Modus:            DRY-RUN (keine Änderungen angewandt)",
        "mode_apply": "Modus:            APPLY",
        "discovered": "Erkannte Keys:    {count} lokaler Key-Name(n) nur im Prozessspeicher (Werte verborgen)",
        "saved_env": "In .env gesich.:  {count} neu erkannte(r) Key(s) geschrieben (Modus 0600, bestehende unverändert)",
        "preset_info": "Erstsetup-Preset: {profile} (Sprache: {lang}; nur Defaults, eigene Werte bleiben erhalten)",
        "preset_backup": "Preset-Backup:    secret-freier Snapshot vor Änderung gesichert (Modus 0600)",
        "actions": "\nAktionen:",
        "warnings": "\nWarnungen:",
        "errors": "\nFehler:",
        "next_steps": "\nNächste Schritte:",
        "confirm_apply": "Geplante lokale API-Verknüpfungen jetzt anwenden? [j/N]: ",
        "aborted": "Abgebrochen. Keine API-Änderungen vorgenommen.",
        "err_yes": "Nicht-interaktives --apply erfordert --yes nach Prüfung der --dry-run-Ausgabe.",
        "err_recovery": "Blockiert: Installer-Recovery-Journal meldet unvollständigen/ungültigen Zustand. Zuerst `python3 scripts/install.py --doctor` ausführen.",
        "seerr_manual": "Seerr erfordert zuerst eine persönliche Erstanmeldung über Jellyfin; Wizard lokal abschließen und Radarr/Sonarr dort eintragen (siehe SERVICE_SETUP.de.md; keine automatische Mutation).",
        "bazarr_manual": "Bazarr bleibt standardmäßig manuell (siehe SERVICE_SETUP.de.md für Sprach-/Score-/Provider-Checkliste oder Opt-in --bazarr-link nur für Radarr/Sonarr mit 0 Providern).",
        "maintainerr_manual": "Maintainerr-Löschregeln werden niemals automatisch angelegt; forceSeerr, arrAction und visibleOnHome=false lokal prüfen (siehe SERVICE_SETUP.de.md).",
        "sab_whitelist_missing": "SABnzbd host_whitelist enthält '{host}' nicht. '{host}' lokal unter SABnzbd Config -> Special -> host_whitelist ergänzen (Host-Prüfung aktiv lassen, niemals '*') oder Opt-in --sab-allow-internal-host / --preset conservative nutzen (frisches SABnzbd benötigt zusätzlich Kategorien 'movies'/'tv').",
        "jellyfin_manual": "Jellyfin-API-Key fehlt: persönlichen First-Run-Wizard abschließen und API-Key lokal unter Dashboard -> API-Schlüssel anlegen (oder JELLYFIN_API_KEY in .env eintragen).",
        "jellyfin_realtime_note": "Mindestens eine Jellyfin-Film-/Serienbibliothek hat EnableRealtimeMonitor=false (Importe bleiben bis zum 12h-Scan unsichtbar, auch bei Media/Updated 204). Für lokale Laufwerke aktivieren (oder per Opt-in --enable-jellyfin-realtime-monitor --apply); bei NFS/SMB manuellen Scan/12h-Fallback beibehalten.",
        "jellyfin_library_missing_note": "Jellyfin-Film-/Serienbibliotheken unter Dashboard -> Bibliotheken anlegen und für lokale Laufwerke die Echtzeitüberwachung aktivieren (NFS/SMB: manueller Scan oder 12h-Fallback).",
        "prowlarr_indexers_note": "Es werden null Indexer oder Usenet-Server automatisch angelegt; nur eigene autorisierte Quellen lokal ergänzen.",
    },
}


def _msg(key: str, lang: str = "en", **kwargs: Any) -> str:
    table = _MESSAGES.get(lang, _MESSAGES["en"])
    tpl = table.get(key, _MESSAGES["en"].get(key, key))
    return tpl.format(**kwargs) if kwargs else tpl


def load_env_file(path: Path) -> dict[str, str]:
    """Read key=value entries from a local .env file without modifying os.environ."""
    values: dict[str, str] = {}
    if path.is_symlink() or not path.is_file():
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


def _validate_service_url(url: str, *, use_loopback: bool, label: str) -> str:
    """Validate URL strictly against local loopback or known internal Docker service names."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError(f"{label}: URL is empty.")
    if UNSAFE_URL_CTRL_RE.search(raw):
        raise ValueError(f"{label}: URL contains control characters.")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"{label}: unsupported URL scheme {parsed.scheme!r} (only http/https allowed).")
    if parsed.username or parsed.password:
        raise ValueError(f"{label}: embedded credentials in URL are forbidden.")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{label}: query strings and fragments in base service URLs are forbidden.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError(f"{label}: URL missing hostname.")
    if use_loopback and host not in LOOPBACK_HOSTS:
        raise ValueError(f"{label}: host {host!r} rejected (loopback-only mode requires 127.0.0.1/::1/localhost).")
    if not use_loopback and host not in (LOOPBACK_HOSTS | INTERNAL_SERVICE_HOSTS):
        raise ValueError(f"{label}: host {host!r} rejected (only loopback or known internal service hosts allowed).")
    if parsed.port is not None and not (1 <= parsed.port <= 65535):
        raise ValueError(f"{label}: invalid port.")
    return raw.rstrip("/")


def _describe_open_oserror(exc: OSError, label: str) -> str:
    code = exc.errno
    if code == errno.ELOOP:
        return f"refused symlink: {label}"
    if code in (errno.EACCES, errno.EPERM):
        return (
            f"permission denied ({errno.errorcode.get(code, 'EACCES')}) reading {label} "
            "(likely rootless Docker subuid ownership or restrictive 0600 mode; enter API keys locally in 0600 .env, never chmod 777)"
        )
    if code == errno.ENOTDIR:
        return f"not a directory: {label}"
    return f"unreadable path ({errno.errorcode.get(code or 0, type(exc).__name__)}): {label}"


def _open_nofollow_regular(config_dir: Path, subdir: str, filename: str, *, max_bytes: int) -> tuple[bytes | None, str]:
    """Walk config_dir/subdir/filename with O_NOFOLLOW on every segment and verify ownership/mode/size."""
    if not subdir or not filename or ".." in Path(subdir).parts or "/" in filename or ".." in Path(filename).parts:
        return None, f"unsafe relative config path rejected ({subdir}/{filename})"
    if not config_dir.is_absolute():
        return None, f"CONFIG_DIR must be absolute for key discovery: {config_dir}"
    if config_dir.is_symlink():
        return None, f"CONFIG_DIR is a symlink (refused): {config_dir}"
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    base_fd = -1
    sub_fd = -1
    file_fd = -1
    try:
        # Walk every path component from root to config_dir with O_NOFOLLOW to block symlinked parents.
        parts = config_dir.parts
        if not parts or parts[0] != os.sep:
            return None, f"invalid CONFIG_DIR path: {config_dir}"
        cur_fd = os.open(os.sep, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            for part in parts[1:]:
                if part in ("", "."):
                    continue
                if part == "..":
                    os.close(cur_fd)
                    return None, f"traversal segment rejected in CONFIG_DIR: {config_dir}"
                nxt_fd = os.open(part, dir_flags, dir_fd=cur_fd)
                os.close(cur_fd)
                cur_fd = nxt_fd
            base_fd = cur_fd
        except OSError as exc:
            os.close(cur_fd)
            return None, _describe_open_oserror(exc, f"CONFIG_DIR path ({subdir}/{filename})")

        try:
            walk_fd = base_fd
            opened_intermediate: list[int] = []
            try:
                for seg in Path(subdir).parts:
                    if seg in ("", "."):
                        continue
                    nxt = os.open(seg, dir_flags, dir_fd=walk_fd)
                    opened_intermediate.append(nxt)
                    walk_fd = nxt
                sub_fd = opened_intermediate.pop()
            finally:
                for ifd in opened_intermediate:
                    try:
                        os.close(ifd)
                    except OSError:
                        pass
        except FileNotFoundError:
            return None, ""
        except OSError as exc:
            return None, _describe_open_oserror(exc, f"directory {subdir}")

        try:
            file_fd = os.open(filename, file_flags, dir_fd=sub_fd)
        except FileNotFoundError:
            return None, ""
        except OSError as exc:
            return None, _describe_open_oserror(exc, f"{subdir}/{filename}")

        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            return None, f"not a regular file: {subdir}/{filename}"
        uid = os.geteuid()
        if st.st_uid not in (uid, 0):
            rng = ic.read_subuid_range()
            if rng is not None and rng[0] <= st.st_uid < rng[0] + rng[1]:
                return None, (
                    f"unexpected owner uid={st.st_uid} (mapped into local subuid range {rng[0]}..{rng[0] + rng[1] - 1}; "
                    f"likely rootless Docker user-namespace mapping — owner check stays fail-closed; enter API keys locally in 0600 .env): "
                    f"{subdir}/{filename}"
                )
            return None, f"unexpected owner uid={st.st_uid} (expected {uid} or 0): {subdir}/{filename}"
        if st.st_mode & 0o002:
            return None, f"world-writable file refused: {subdir}/{filename}"
        if st.st_size <= 0 or st.st_size > max_bytes:
            return None, f"file size out of bounds ({st.st_size} bytes): {subdir}/{filename}"

        with os.fdopen(file_fd, "rb") as fh:
            file_fd = -1
            data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            return None, f"file exceeded max size limit: {subdir}/{filename}"
        return data, ""
    finally:
        for fd in (file_fd, sub_fd, base_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


_PARSE_ERROR_MESSAGES: dict[str, str] = {
    "xml_dtd_forbidden": "XML DTD or ENTITY declarations are forbidden",
    "xml_invalid_encoding": "invalid XML encoding",
    "xml_invalid_syntax": "invalid XML syntax",
    "xml_unexpected_root": "unexpected XML root tag",
    "xml_missing_apikey": "missing <ApiKey>",
    "xml_invalid_format": "API key format rejected",
    "sab_invalid_encoding": "invalid UTF-8 in sabnzbd.ini",
    "sab_missing_apikey": "missing api_key",
    "sab_invalid_format": "SABnzbd API key format rejected",
    "bazarr_invalid_encoding": "invalid UTF-8 in config.yaml",
    "bazarr_missing_apikey": "missing auth.apikey",
    "bazarr_invalid_format": "Bazarr API key format rejected",
}


def _extract_xml_apikey_code(raw: bytes) -> tuple[str, str]:
    """Parse *arr config.xml safely (reject DTD/external entities) returning a closed error code."""
    if UNSAFE_XML_DTD_RE.search(raw):
        return "", "xml_dtd_forbidden"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "", "xml_invalid_encoding"
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return "", "xml_invalid_syntax"
    if root.tag != "Config":
        return "", "xml_unexpected_root"
    node = root.find("ApiKey")
    val = (node.text or "").strip() if node is not None else ""
    if not val:
        return "", "xml_missing_apikey"
    if not VALID_API_KEY_RE.fullmatch(val):
        return "", "xml_invalid_format"
    return val, ""


def _extract_sab_apikey_code(raw: bytes) -> tuple[str, str]:
    """Parse api_key from sabnzbd.ini safely returning a closed error code."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "", "sab_invalid_encoding"
    m = re.search(r"^\s*api_key\s*=\s*([^\s]+)\s*$", text, re.MULTILINE)
    if not m:
        return "", "sab_missing_apikey"
    val = m.group(1).strip().strip('"').strip("'")
    if not VALID_API_KEY_RE.fullmatch(val):
        return "", "sab_invalid_format"
    return val, ""


def _extract_bazarr_apikey_code(raw: bytes) -> tuple[str, str]:
    """Parse auth.apikey from Bazarr config.yaml without PyYAML (top-level auth section only)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "", "bazarr_invalid_encoding"
    section = ""
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m_sec = re.match(r"^([A-Za-z0-9_-]+):\s*(?:#.*)?$", line)
        if m_sec:
            section = m_sec.group(1)
            continue
        if section == "auth":
            m_key = re.match(r"^  apikey:\s*([^\s#]+)\s*(?:#.*)?$", line)
            if m_key:
                val = m_key.group(1).strip().strip('"').strip("'")
                if not val or val in ("''", '""'):
                    return "", "bazarr_missing_apikey"
                if not VALID_API_KEY_RE.fullmatch(val):
                    return "", "bazarr_invalid_format"
                return val, ""
    return "", "bazarr_missing_apikey"


def _extract_xml_apikey(raw: bytes) -> tuple[str, str]:
    """Parse *arr config.xml safely returning (value, fixed static error message)."""
    val, code = _extract_xml_apikey_code(raw)
    return val, _PARSE_ERROR_MESSAGES[code] if code else ""


def _extract_sab_apikey(raw: bytes) -> tuple[str, str]:
    """Parse api_key from sabnzbd.ini safely returning (value, fixed static error message)."""
    val, code = _extract_sab_apikey_code(raw)
    return val, _PARSE_ERROR_MESSAGES[code] if code else ""


def discover_local_api_keys(
    config_dir: Path,
    *,
    services: set[str],
    authorized_root: Path | None = None,
    max_bytes: int = MAX_CONFIG_FILE_BYTES,
) -> tuple[dict[str, str], list[str], list[str]]:
    """Safely discover service-generated API keys strictly under config_dir (never returns values in warnings)."""
    discovered: dict[str, str] = {}
    discovered_names: list[str] = []
    warnings: list[str] = []

    if not config_dir.is_absolute():
        return discovered, discovered_names, [f"CONFIG_DIR must be absolute for key discovery: {config_dir}"]
    if config_dir.is_symlink():
        return discovered, discovered_names, [f"Refused symlink CONFIG_DIR: {config_dir}"]
    if authorized_root is not None:
        try:
            config_dir.resolve(strict=False).relative_to(authorized_root.resolve(strict=False))
        except ValueError:
            return discovered, discovered_names, [
                f"CONFIG_DIR {config_dir} is outside authorized root {authorized_root}; key discovery refused."
            ]

    for env_key, (subdir, filename, kind, svc) in KEY_FILE_SPECS.items():
        if svc not in services:
            continue
        raw, err = _open_nofollow_regular(config_dir, subdir, filename, max_bytes=max_bytes)
        if err:
            warnings.append(err)
            continue
        if raw is None:
            continue
        if kind == "xml":
            val, err_code = _extract_xml_apikey_code(raw)
        elif kind == "yaml_auth":
            val, err_code = _extract_bazarr_apikey_code(raw)
        else:
            val, err_code = _extract_sab_apikey_code(raw)
        if err_code:
            warnings.append(f"{subdir}/{filename}: {_PARSE_ERROR_MESSAGES.get(err_code, 'invalid config format')}")
            continue
        discovered[env_key] = val
        discovered_names.append(env_key)

    return discovered, discovered_names, warnings


def save_discovered_keys_to_env(
    env_path: Path,
    discovered: dict[str, str],
    existing_env: dict[str, str],
) -> list[str]:
    """Write ONLY newly discovered empty keys into an existing/new 0600 .env (never overwrites non-empty keys)."""
    if env_path.is_symlink():
        raise ValueError(f"Refusing to write to symlink .env: {env_path}")
    to_add = {k: v for k, v in discovered.items() if v and not existing_env.get(k, "").strip()}
    if not to_add:
        return []
    base = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    lines = base.splitlines()
    remaining = dict(to_add)
    out_lines: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k, v = stripped.split("=", 1)
            ck = k.strip()
            cv = v.strip().strip('"').strip("'")
            if ck in remaining and not cv:
                out_lines.append(f"{ck}={remaining.pop(ck)}")
                continue
        out_lines.append(raw)
    for k in sorted(remaining):
        out_lines.append(f"{k}={remaining[k]}")
    ic._atomic_write_private(env_path, "\n".join(out_lines) + "\n")
    return sorted(to_add)


def resolve_service_ports(env: dict[str, str], *, use_os_env: bool = False) -> dict[str, int]:
    """Resolve and strictly validate local loopback service ports.

    Priority:
      - When ``use_os_env=True`` (CLI default): non-empty ``os.environ`` > ``env`` (.env file) > defaults.
      - When ``use_os_env=False`` (Web Panel): strictly ``env`` (.env file) > defaults (no shell widening).
    """
    specs = {svc: (env_key, DEFAULT_SERVICE_PORTS[svc]) for svc, env_key in PORT_ENV_KEYS.items()}
    return ic.resolve_ports_map(env, specs, os_env=dict(os.environ) if use_os_env else None)


def classify_bootstrap_hint(text: str) -> str:
    """Map sanitized error/detail text to a stable remediation hint code."""
    low = (text or "").lower()
    if any(t in low for t in ("host_whitelist", "hostname verification failed")):
        return "host_whitelist"
    if any(t in low for t in ("not writable", "is not writable", "read-only file system")):
        return "unwritable"
    if "configured category missing" in low:
        return "category_missing"
    if any(t in low for t in ("http 401", "http 403", "unauthorized", "forbidden", "authentication rejected")):
        return "auth_failed"
    if any(t in low for t in ("permission denied", "eacces", "unexpected owner uid=")):
        return "permission_denied"
    if any(t in low for t in ("timeout", "timed out")):
        return "timeout"
    if any(t in low for t in ("http 301", "http 302", "http 303", "http 307", "http 308", "redirect")):
        return "redirect_blocked"
    if any(t in low for t in ("connection refused", "connectionreset", "urlerror", "broken pipe", "remote disconnected", "eoferror")):
        return "unreachable"
    if any(t in low for t in ("outside authorized root", "symlink", "traversal")):
        return "path_blocked"
    if "recovery" in low:
        return "recovery_incomplete"
    if any(t in low for t in ("not set", "missing")):
        return "missing_key"
    return "error"


def get_hint_text(code: str, lang: str = "en") -> str:
    table = HINT_TEXT.get(lang, HINT_TEXT["en"])
    return table.get(code, HINT_TEXT["en"].get("error", ""))


def summarize_bootstrap_actions(report: dict[str, Any]) -> dict[str, int]:
    """Summarize action statuses (splitting missing-key skips for beginner-friendly UI)."""
    counts = {
        "exists": 0,
        "planned": 0,
        "created": 0,
        "updated": 0,
        "missing_key": 0,
        "skipped": 0,
        "skipped_customized": 0,
        "skipped_unsupported_version": 0,
        "manual_step_required": 0,
        "warnings": len(report.get("warnings") or []),
        "error": 0,
    }
    for act in report.get("actions", []):
        st = str(act.get("status") or "")
        detail = str(act.get("detail") or "").lower()
        if st == "skipped" and ("not set" in detail or "missing" in detail):
            counts["missing_key"] += 1
        elif st in counts:
            counts[st] += 1
    if not counts["error"] and report.get("errors"):
        counts["error"] = len(report["errors"])
    return counts


def compute_bootstrap_plan_sha256(
    report: dict[str, Any],
    *,
    profiles: set[str] | None = None,
    discover_keys: bool = False,
    preset_profile: str = "none",
    preset_lang: str = "en",
    enable_jellyfin_realtime_monitor: bool = False,
    jellyfin_id_naming: bool = False,
    delay_minutes: int = 0,
    delay_bypass_cf_score: int = 0,
    arr_auto_unmonitor: bool = False,
    arr_delete_empty_folders: bool = False,
    arr_remove_completed: bool = False,
    arr_remove_failed: bool = False,
    prowlarr_anime_categories: bool = False,
    sab_low_impact: bool = False,
    sab_safety: bool = False,
    sab_allow_internal_host: bool = False,
    bazarr_link: bool = False,
    bazarr_defaults: bool = False,
) -> str:
    """Compute canonical SHA-256 binding previewed bootstrap actions, scope, and service state."""
    canonical = {
        "profiles": sorted(profiles) if profiles is not None else None,
        "discover_keys": bool(discover_keys),
        "preset_profile": str(preset_profile or "none"),
        "preset_lang": str(preset_lang or "en"),
        "enable_jellyfin_realtime_monitor": bool(enable_jellyfin_realtime_monitor),
        "jellyfin_id_naming": bool(jellyfin_id_naming),
        "delay_minutes": int(delay_minutes),
        "delay_bypass_cf_score": int(delay_bypass_cf_score),
        "arr_auto_unmonitor": bool(arr_auto_unmonitor),
        "arr_delete_empty_folders": bool(arr_delete_empty_folders),
        "arr_remove_completed": bool(arr_remove_completed),
        "arr_remove_failed": bool(arr_remove_failed),
        "prowlarr_anime_categories": bool(prowlarr_anime_categories),
        "sab_low_impact": bool(sab_low_impact),
        "sab_safety": bool(sab_safety),
        "sab_allow_internal_host": bool(sab_allow_internal_host),
        "bazarr_link": bool(bazarr_link),
        "bazarr_defaults": bool(bazarr_defaults),
        "configured_services": list(report.get("configured_services") or []),
        "discovered_key_names": list(report.get("discovered_key_names") or []),
        "actions": [
            {
                "service": str(a.get("service") or ""),
                "kind": str(a.get("kind") or ""),
                "target": str(a.get("target") or ""),
                "status": str(a.get("status") or ""),
                "detail": str(a.get("detail") or ""),
            }
            for a in (report.get("actions") or [])
        ],
        "warnings": list(report.get("warnings") or []),
        "errors": list(report.get("errors") or []),
        "next_steps": list(report.get("next_steps") or []),
    }
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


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
    remove_completed: bool = False,
    remove_failed: bool = False,
) -> dict[str, Any]:
    cat_field = "movieCategory" if app == "radarr" else "tvCategory"
    return {
        "enable": True,
        "protocol": "usenet",
        "priority": 1,
        "removeCompletedDownloads": bool(remove_completed),
        "removeFailedDownloads": bool(remove_failed),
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


def _build_prowlarr_app_payload(
    *,
    target_app: str,
    prowlarr_internal_url: str,
    target_internal_url: str,
    target_api_key: str,
    app_profile_id: int,
    include_anime_categories: bool = False,
) -> dict[str, Any]:
    is_radarr = target_app == "radarr"
    impl = "Radarr" if is_radarr else "Sonarr"
    cats = DEFAULT_RADARR_CATEGORIES if is_radarr else DEFAULT_SONARR_CATEGORIES
    field_map: dict[str, Any] = {
        "prowlarrUrl": prowlarr_internal_url,
        "baseUrl": target_internal_url,
        "apiKey": target_api_key,
        "syncCategories": list(cats),
    }
    if not is_radarr and include_anime_categories:
        field_map["animeSyncCategories"] = list(OPT_IN_SONARR_ANIME_CATEGORIES)
    return {
        "name": impl,
        "syncLevel": "fullSync",
        "enable": True,
        "appProfileId": app_profile_id,
        "implementation": impl,
        "configContract": f"{impl}Settings",
        "fields": _arr_fields(field_map),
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
    sab_prereq_error: str = "",
    sab_host_whitelist_missing: str = "",
    arr_remove_completed: bool = False,
    arr_remove_failed: bool = False,
    preset_backup_file: Path | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    backup_written = False
    base = base_url.rstrip("/")
    headers = {"X-Api-Key": api_key, "Content-Type": "application/json"}

    def _record(kind: str, target: str, status: str, detail: str = "") -> None:
        entry: dict[str, Any] = {"service": app, "kind": kind, "target": target, "status": status}
        if detail:
            entry["detail"] = sanitize_text(detail)
        actions.append(entry)

    def _get_list(path: str, label: str) -> list[dict[str, Any]] | None:
        st, body, err = client.request(
            "GET",
            f"{base}{path}",
            headers=headers,
            timeout=timeout,
            service=app,
            max_retries=0,
            allow_redirects=False,
            disable_proxy=True,
        )
        if err is not None or st is None or st >= 400 or not isinstance(body, list):
            errors.append(f"{app}: failed reading {label} ({sanitize_text(err or f'HTTP {st}')})")
            return None
        return body

    def _post(path: str, payload: dict[str, Any], kind: str, target: str) -> None:
        if not apply:
            _record(kind, target, "planned")
            return
        st, _, err = client.request(
            "POST",
            f"{base}{path}",
            headers=headers,
            data=payload,
            timeout=timeout,
            service=app,
            max_retries=0,
            allow_redirects=False,
            disable_proxy=True,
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
        sab_clients = [
            c for c in clients
            if isinstance(c, dict) and str(c.get("implementation", "")).lower() == "sabnzbd"
        ]
        if sab_clients:
            if not (arr_remove_completed or arr_remove_failed):
                _record("download_client", "SABnzbd", "exists")
            elif len(sab_clients) != 1 or isinstance(sab_clients[0].get("id"), bool) or not isinstance(sab_clients[0].get("id"), int):
                _record("download_client", "SABnzbd", "skipped_customized", "ambiguous existing SABnzbd clients")
            else:
                existing_sab = sab_clients[0]
                cid = existing_sab["id"]
                updates: dict[str, bool] = {}
                unexpected_flags: list[str] = []
                if arr_remove_completed:
                    val_c = existing_sab.get("removeCompletedDownloads")
                    if val_c is False:
                        updates["removeCompletedDownloads"] = True
                    elif not isinstance(val_c, bool):
                        unexpected_flags.append("removeCompletedDownloads")
                if arr_remove_failed:
                    val_f = existing_sab.get("removeFailedDownloads")
                    if val_f is False:
                        updates["removeFailedDownloads"] = True
                    elif not isinstance(val_f, bool):
                        unexpected_flags.append("removeFailedDownloads")
                if not updates:
                    if unexpected_flags:
                        _record("download_client", "SABnzbd", "skipped_customized", f"preserved: {', '.join(unexpected_flags)}")
                    else:
                        _record("download_client", "SABnzbd", "exists")
                elif not apply:
                    _record(
                        "download_client",
                        "SABnzbd",
                        "planned",
                        f"cleanup flags: {','.join(sorted(updates))}",
                    )
                else:
                    prev_non_secret = {
                        "name": str(existing_sab.get("name") or "SABnzbd"),
                        "implementation": str(existing_sab.get("implementation") or "Sabnzbd"),
                        "removeCompletedDownloads": existing_sab.get("removeCompletedDownloads"),
                        "removeFailedDownloads": existing_sab.get("removeFailedDownloads"),
                    }
                    bk_ok = True
                    if preset_backup_file is not None:
                        try:
                            bp._save_backup_snapshot(
                                preset_backup_file,
                                {
                                    "timestamp": int(time.time()),
                                    "service": app,
                                    "version": "downloadclient",
                                    "previous": {"download_client_cleanup": prev_non_secret},
                                },
                            )
                            backup_written = True
                        except (OSError, ValueError) as exc:
                            msg = f"preset backup failed ({sanitize_text(type(exc).__name__)}); refusing mutations"
                            errors.append(f"{app}: {msg}")
                            _record("download_client", "SABnzbd", "error", msg)
                            bk_ok = False
                    if bk_ok:
                        put_payload = dict(existing_sab)
                        put_payload.update(updates)
                        ok_u, err_u = bp._arr_put_section(
                            client=client,
                            base=base,
                            headers=headers,
                            endpoint="/api/v3/downloadclient",
                            payload=put_payload,
                            timeout=timeout,
                            service=app,
                        )
                        if not ok_u:
                            errors.append(f"{app}: failed updating download_client 'SABnzbd' ({err_u})")
                            _record("download_client", "SABnzbd", "error", err_u)
                        else:
                            st_rb, rb_obj, err_rb = client.request(
                                "GET",
                                f"{base}/api/v3/downloadclient/{cid}",
                                headers=headers,
                                timeout=timeout,
                                service=app,
                                max_retries=0,
                                allow_redirects=False,
                                disable_proxy=True,
                            )
                            if err_rb is not None or st_rb != 200 or not isinstance(rb_obj, dict):
                                msg = f"readback failed ({sanitize_text(err_rb or f'HTTP {st_rb}')})"
                                errors.append(f"{app}: download_client 'SABnzbd' {msg}")
                                _record("download_client", "SABnzbd", "error", msg)
                            else:
                                bad = sorted(k for k, v in updates.items() if rb_obj.get(k) is not v)
                                if bad:
                                    msg = f"readback mismatch on {', '.join(bad)}"
                                    errors.append(f"{app}: download_client 'SABnzbd' {msg}")
                                    _record("download_client", "SABnzbd", "error", msg)
                                else:
                                    _record(
                                        "download_client",
                                        "SABnzbd",
                                        "updated",
                                        f"cleanup flags: {','.join(sorted(updates))}",
                                    )
        elif not sab_key:
            _record("download_client", "SABnzbd", "skipped", "SABNZBD_API_KEY not set")
        elif sab_prereq_error and apply:
            _record("download_client", "SABnzbd", "skipped", f"blocked by failed SABnzbd preset prerequisite ({sab_prereq_error})")
        elif sab_host_whitelist_missing:
            msg = _msg("sab_whitelist_missing", "en", host=sab_host_whitelist_missing)
            if apply:
                errors.append(f"{app}: {msg}")
                _record("download_client", "SABnzbd", "error", msg)
            else:
                _record("download_client", "SABnzbd", "skipped", msg)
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
                remove_completed=arr_remove_completed,
                remove_failed=arr_remove_failed,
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

    if backup_written:
        actions.append(
            {
                "service": app,
                "kind": "preset_backup",
                "target": "download_client",
                "status": "saved",
                "detail": "non-secret pre-write backup saved (0600)",
            }
        )
    return actions, errors


def _plan_and_apply_prowlarr(
    *,
    base_url: str,
    api_key: str,
    prowlarr_internal_url: str,
    targets: list[tuple[str, str, str]],
    apply: bool,
    client: HttpClient,
    timeout: float = 8.0,
    prowlarr_anime_categories: bool = False,
    preset_backup_file: Path | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Register Radarr/Sonarr app links inside Prowlarr (strictly ZERO indexers)."""
    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    base = base_url.rstrip("/")
    headers = {"X-Api-Key": api_key, "Content-Type": "application/json"}

    def _record(target: str, status: str, detail: str = "") -> None:
        entry: dict[str, Any] = {"service": "prowlarr", "kind": "application", "target": target, "status": status}
        if detail:
            entry["detail"] = sanitize_text(detail)
        actions.append(entry)

    st, apps, err = client.request(
        "GET",
        f"{base}/api/v1/applications",
        headers=headers,
        timeout=timeout,
        service="prowlarr",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    if err is not None or st is None or st >= 400 or not isinstance(apps, list):
        errors.append(f"prowlarr: failed reading applications ({sanitize_text(err or f'HTTP {st}')})")
        return actions, errors

    # Resolve real default appProfileId instead of assuming a hardcoded value.
    app_profile_id = 1
    p_st, profiles, p_err = client.request(
        "GET",
        f"{base}/api/v1/appprofile",
        headers=headers,
        timeout=timeout,
        service="prowlarr",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    if p_err is None and p_st == 200 and isinstance(profiles, list):
        first_id = next(
            (int(p["id"]) for p in profiles if isinstance(p, dict) and isinstance(p.get("id"), int)),
            None,
        )
        if first_id is not None:
            app_profile_id = first_id

    for target_app, target_internal_url, target_key in targets:
        display_name = "Radarr" if target_app == "radarr" else "Sonarr"
        matching_apps = [
            a for a in apps
            if isinstance(a, dict)
            and (
                str(a.get("implementation", "")).lower() == target_app
                or str(a.get("name", "")).lower() == target_app
            )
        ]
        if matching_apps:
            if target_app != "sonarr" or not prowlarr_anime_categories:
                _record(display_name, "exists")
                continue
            if len(matching_apps) != 1 or isinstance(matching_apps[0].get("id"), bool) or not isinstance(matching_apps[0].get("id"), int):
                _record(display_name, "skipped_customized", "ambiguous existing Sonarr application")
                continue
            existing_app = matching_apps[0]
            app_id = existing_app["id"]
            fields = existing_app.get("fields") if isinstance(existing_app.get("fields"), list) else []
            anime_field = next((f for f in fields if isinstance(f, dict) and f.get("name") == "animeSyncCategories"), None)
            cur_cats = anime_field.get("value") if isinstance(anime_field, dict) else []
            has_malformed_cats = (
                isinstance(cur_cats, list)
                and any(not isinstance(x, int) or isinstance(x, bool) for x in cur_cats)
            ) or (cur_cats is not None and not isinstance(cur_cats, list))
            cur_list = (
                [int(x) for x in cur_cats if isinstance(x, int) and not isinstance(x, bool)]
                if isinstance(cur_cats, list)
                else []
            )
            if has_malformed_cats:
                _record(display_name, "skipped_customized", "preserved existing animeSyncCategories (unexpected format)")
            elif set(OPT_IN_SONARR_ANIME_CATEGORIES).issubset(set(cur_list)):
                _record(display_name, "exists", f"animeSyncCategories={cur_list}")
            elif cur_list:
                _record(display_name, "skipped_customized", f"preserved existing animeSyncCategories={cur_list}")
            elif not apply:
                _record(display_name, "planned", f"animeSyncCategories={OPT_IN_SONARR_ANIME_CATEGORIES}")
            else:
                bk_ok = True
                if preset_backup_file is not None:
                    try:
                        bp._save_backup_snapshot(
                            preset_backup_file,
                            {
                                "timestamp": int(time.time()),
                                "service": "prowlarr",
                                "version": "application",
                                "previous": {"sonarr_anime_categories": list(cur_list)},
                            },
                        )
                        actions.append(
                            {
                                "service": "prowlarr",
                                "kind": "preset_backup",
                                "target": display_name,
                                "status": "saved",
                                "detail": "non-secret pre-write backup saved (0600)",
                            }
                        )
                    except (OSError, ValueError) as exc:
                        msg = f"preset backup failed ({sanitize_text(type(exc).__name__)}); refusing mutations"
                        errors.append(f"prowlarr: {msg}")
                        _record(display_name, "error", msg)
                        bk_ok = False
                if bk_ok:
                    new_fields = []
                    replaced = False
                    for f in fields:
                        if isinstance(f, dict) and f.get("name") == "animeSyncCategories":
                            new_fields.append({**f, "value": list(OPT_IN_SONARR_ANIME_CATEGORIES)})
                            replaced = True
                        else:
                            new_fields.append(f)
                    if not replaced:
                        new_fields.append({"name": "animeSyncCategories", "value": list(OPT_IN_SONARR_ANIME_CATEGORIES)})
                    put_payload = {**existing_app, "fields": new_fields}
                    ok_u, err_u = bp._arr_put_section(
                        client=client,
                        base=base,
                        headers=headers,
                        endpoint="/api/v1/applications",
                        payload=put_payload,
                        timeout=timeout,
                        service="prowlarr",
                    )
                    if not ok_u:
                        errors.append(f"prowlarr: failed updating application '{display_name}' ({err_u})")
                        _record(display_name, "error", err_u)
                    else:
                        st_rb, rb_obj, err_rb = client.request(
                            "GET",
                            f"{base}/api/v1/applications/{app_id}",
                            headers=headers,
                            timeout=timeout,
                            service="prowlarr",
                            max_retries=0,
                            allow_redirects=False,
                            disable_proxy=True,
                        )
                        rb_fields = rb_obj.get("fields") if (err_rb is None and st_rb == 200 and isinstance(rb_obj, dict) and isinstance(rb_obj.get("fields"), list)) else None
                        if rb_fields is None:
                            msg = f"readback failed ({sanitize_text(err_rb or f'HTTP {st_rb}')})"
                            errors.append(f"prowlarr: application '{display_name}' {msg}")
                            _record(display_name, "error", msg)
                        else:
                            rb_af = next((f for f in rb_fields if isinstance(f, dict) and f.get("name") == "animeSyncCategories"), None)
                            rb_vals = rb_af.get("value") if isinstance(rb_af, dict) and isinstance(rb_af.get("value"), list) else []
                            if set(OPT_IN_SONARR_ANIME_CATEGORIES).issubset({x for x in rb_vals if isinstance(x, int) and not isinstance(x, bool)}):
                                _record(display_name, "updated", f"animeSyncCategories={OPT_IN_SONARR_ANIME_CATEGORIES}")
                            else:
                                msg = "readback mismatch on animeSyncCategories"
                                errors.append(f"prowlarr: application '{display_name}' {msg}")
                                _record(display_name, "error", msg)
            continue
        if not target_key:
            _record(display_name, "skipped", f"{target_app.upper()}_API_KEY not set")
            continue
        if not apply:
            detail = f"animeSyncCategories={OPT_IN_SONARR_ANIME_CATEGORIES}" if (target_app == "sonarr" and prowlarr_anime_categories) else ""
            _record(display_name, "planned", detail)
            continue
        payload = _build_prowlarr_app_payload(
            target_app=target_app,
            prowlarr_internal_url=prowlarr_internal_url,
            target_internal_url=target_internal_url,
            target_api_key=target_key,
            app_profile_id=app_profile_id,
            include_anime_categories=prowlarr_anime_categories,
        )
        st_p, _, err_p = client.request(
            "POST",
            f"{base}/api/v1/applications",
            headers=headers,
            data=payload,
            timeout=timeout,
            service="prowlarr",
            max_retries=0,
            allow_redirects=False,
            disable_proxy=True,
        )
        if err_p is not None or st_p is None or st_p >= 400:
            msg = sanitize_text(err_p or f"HTTP {st_p}")
            errors.append(f"prowlarr: failed creating application '{display_name}' ({msg})")
            _record(display_name, "error", msg)
        else:
            _record(display_name, "created")

    return actions, errors


def _selected_services_from_profiles(profiles: set[str] | None) -> set[str] | None:
    if profiles is None:
        return None
    svcs: set[str] = {"jellyfin"}
    if "media-management" in profiles:
        svcs.update({"radarr", "sonarr", "bazarr"})
    if "usenet" in profiles:
        svcs.update({"prowlarr", "sabnzbd"})
    if "requests" in profiles:
        svcs.add("seerr")
    return svcs


def _plan_and_apply_jellyfin_libraries(
    *,
    base_url: str,
    api_key: str,
    enable_realtime_monitor: bool,
    apply: bool,
    client: HttpClient,
    timeout: float = 8.0,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str], dict[str, Any]]:
    """Inspect Jellyfin libraries via Authorization: MediaBrowser Token and optionally enable EnableRealtimeMonitor.

    Existing libraries are NEVER modified unless ``enable_realtime_monitor=True`` AND ``apply=True``.
    All other keys in ``LibraryOptions`` are preserved verbatim when updating.
    """
    actions: list[dict[str, Any]] = []
    warnings: list[str] = []
    errors: list[str] = []
    next_steps: list[str] = []
    hdr = {"Authorization": f'MediaBrowser Token="{api_key}"'}

    st, payload, err = client.request(
        "GET",
        f"{base_url}/Library/VirtualFolders",
        headers=hdr,
        timeout=timeout,
        service="jellyfin",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    if err is not None or st != 200 or not isinstance(payload, list):
        detail = sanitize_text(err or f"HTTP {st}")
        msg = f"jellyfin: unable to read /Library/VirtualFolders ({detail})"
        if enable_realtime_monitor:
            errors.append(msg)
            actions.append(
                {
                    "service": "jellyfin",
                    "kind": "library_monitor",
                    "target": "VirtualFolders",
                    "status": "error",
                    "detail": detail,
                }
            )
        else:
            warnings.append(msg)
            actions.append(
                {
                    "service": "jellyfin",
                    "kind": "library_monitor",
                    "target": "VirtualFolders",
                    "status": "skipped",
                    "detail": detail,
                }
            )
        return actions, warnings, errors, next_steps, summarize_library_realtime_monitoring(None)

    folders = [item for item in payload if isinstance(item, dict)]
    summary = summarize_library_realtime_monitoring(folders)
    if summary.get("missing_movie_library") or summary.get("missing_tv_library"):
        missing_types: list[str] = []
        if summary.get("missing_movie_library"):
            missing_types.append("movies")
        if summary.get("missing_tv_library"):
            missing_types.append("tvshows")
        for mtype in missing_types:
            actions.append(
                {
                    "service": "jellyfin",
                    "kind": "library_monitor",
                    "target": mtype,
                    "status": "manual_step_required",
                    "detail": f"no '{mtype}' library configured yet (enable Real-time monitoring for local drives; NFS/SMB: manual/12h fallback)",
                }
            )
        next_steps.append(_msg("jellyfin_library_missing_note", "en"))

    saw_disabled = False
    for raw in folders:
        ctype = str(raw.get("CollectionType") or "").strip().lower()
        if ctype not in ("movies", "tvshows"):
            continue
        name = str(raw.get("Name") or "").strip() or ctype
        item_id = str(raw.get("ItemId") or raw.get("Id") or "").strip()
        opts = raw.get("LibraryOptions")
        raw_mon = opts.get("EnableRealtimeMonitor") if isinstance(opts, dict) else None
        if raw_mon is True:
            actions.append(
                {
                    "service": "jellyfin",
                    "kind": "library_monitor",
                    "target": name,
                    "status": "exists",
                    "detail": "EnableRealtimeMonitor=true",
                }
            )
            continue
        if not isinstance(raw_mon, bool) or not isinstance(opts, dict):
            actions.append(
                {
                    "service": "jellyfin",
                    "kind": "library_monitor",
                    "target": name,
                    "status": "skipped",
                    "detail": "EnableRealtimeMonitor unavailable in API response (left unchanged)",
                }
            )
            continue
        saw_disabled = True
        if not enable_realtime_monitor:
            actions.append(
                {
                    "service": "jellyfin",
                    "kind": "library_monitor",
                    "target": name,
                    "status": "manual_step_required",
                    "detail": "EnableRealtimeMonitor=false (local drives: enable; NFS/SMB: manual/12h fallback)",
                }
            )
            continue
        if not item_id:
            err_msg = f"jellyfin: library '{name}' missing ItemId — refused update"
            errors.append(err_msg)
            actions.append(
                {
                    "service": "jellyfin",
                    "kind": "library_monitor",
                    "target": name,
                    "status": "error",
                    "detail": "missing ItemId (left unchanged)",
                }
            )
            continue
        if not apply:
            actions.append(
                {
                    "service": "jellyfin",
                    "kind": "library_monitor",
                    "target": name,
                    "status": "planned",
                    "detail": "EnableRealtimeMonitor: false -> true (existing LibraryOptions preserved; local drives only)",
                }
            )
            continue
        updated_opts = dict(opts)
        updated_opts["EnableRealtimeMonitor"] = True
        pst, _, perr = client.request(
            "POST",
            f"{base_url}/Library/VirtualFolders/LibraryOptions",
            headers={**hdr, "Content-Type": "application/json"},
            data={"Id": item_id, "LibraryOptions": updated_opts},
            timeout=timeout,
            service="jellyfin",
            max_retries=0,
            allow_redirects=False,
            disable_proxy=True,
        )
        if perr is not None or pst is None or not (200 <= pst < 300):
            p_detail = sanitize_text(perr or f"HTTP {pst}")
            errors.append(f"jellyfin: failed updating library_monitor '{name}' ({p_detail})")
            actions.append(
                {
                    "service": "jellyfin",
                    "kind": "library_monitor",
                    "target": name,
                    "status": "error",
                    "detail": p_detail,
                }
            )
            continue
        actions.append(
            {
                "service": "jellyfin",
                "kind": "library_monitor",
                "target": name,
                "status": "updated",
                "detail": "EnableRealtimeMonitor: false -> true (existing LibraryOptions preserved)",
            }
        )

    if saw_disabled and not enable_realtime_monitor:
        next_steps.append(_msg("jellyfin_realtime_note", "en"))
    return actions, warnings, errors, next_steps, summary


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
    profiles: set[str] | None = None,
    discover_keys: bool = False,
    config_dir: Path | None = None,
    authorized_config_root: Path | None = None,
    save_discovered_env: bool = False,
    env_file_path: Path | None = None,
    use_os_env: bool = True,
    service_ports: dict[str, int] | None = None,
    force_internal_urls: bool = False,
    http_timeout: float = 8.0,
    preset_profile: str = "none",
    preset_lang: str = "en",
    preset_backup_file: Path | None = None,
    enable_jellyfin_realtime_monitor: bool = False,
    jellyfin_id_naming: bool = False,
    delay_minutes: int = 0,
    delay_bypass_cf_score: int = 0,
    arr_auto_unmonitor: bool = False,
    arr_delete_empty_folders: bool = False,
    arr_remove_completed: bool = False,
    arr_remove_failed: bool = False,
    prowlarr_anime_categories: bool = False,
    sab_low_impact: bool = False,
    sab_safety: bool = False,
    sab_allow_internal_host: bool = False,
    bazarr_link: bool = False,
    bazarr_defaults: bool = False,
) -> dict[str, Any]:
    """Inspect or apply idempotent local API wiring across configured/selected services."""
    clean_preset, clean_preset_lang = bp.validate_preset_options(preset_profile, preset_lang)
    extras = bp.validate_preset_extras(
        jellyfin_id_naming=jellyfin_id_naming,
        delay_minutes=delay_minutes,
        delay_bypass_cf_score=delay_bypass_cf_score,
        arr_auto_unmonitor=arr_auto_unmonitor,
        arr_delete_empty_folders=arr_delete_empty_folders,
        arr_remove_completed=arr_remove_completed,
        arr_remove_failed=arr_remove_failed,
        prowlarr_anime_categories=prowlarr_anime_categories,
        sab_low_impact=sab_low_impact,
        sab_safety=sab_safety,
        sab_allow_internal_host=sab_allow_internal_host,
        bazarr_link=bazarr_link,
        bazarr_defaults=bazarr_defaults,
    )
    include_conservative = clean_preset == "conservative"
    want_sab_presets = include_conservative or extras["sab_low_impact"] or extras["sab_safety"] or extras["sab_allow_internal_host"]
    want_arr_presets = (
        include_conservative
        or extras["jellyfin_id_naming"]
        or extras["delay_minutes"] > 0
        or extras["arr_auto_unmonitor"]
        or extras["arr_delete_empty_folders"]
    )
    client = http_client or HttpClient(user_agent="mediaserver-bootstrap/2.0")
    tag_list = tags if tags is not None else ["keep", "favorite", "protected"]
    selected_services = _selected_services_from_profiles(profiles)
    if service_ports is None:
        ports = resolve_service_ports(env, use_os_env=use_os_env)
    else:
        ports = dict(DEFAULT_SERVICE_PORTS)
        for svc_k, port_v in service_ports.items():
            if svc_k not in DEFAULT_SERVICE_PORTS:
                continue
            if isinstance(port_v, bool) or not isinstance(port_v, int) or not (1 <= port_v <= 65535):
                raise ValueError(f"Invalid port value for {svc_k}.")
            ports[svc_k] = port_v
    if use_loopback:
        conflict_scope = (selected_services & set(DEFAULT_SERVICE_PORTS)) if selected_services is not None else set(DEFAULT_SERVICE_PORTS)
        port_conflicts = ic.find_host_port_conflicts(
            ports,
            active_services=conflict_scope,
            port_env_keys=PORT_ENV_KEYS,
        )
        if port_conflicts:
            raise ValueError("; ".join(port_conflicts))
    timeout_val = max(1.0, min(float(http_timeout), 15.0))

    def _val(key: str) -> str:
        if use_os_env:
            return (os.getenv(key) or env.get(key) or "").strip()
        return str(env.get(key) or "").strip()

    def _svc_enabled(name: str) -> bool:
        return selected_services is None or name in selected_services

    # Optional explicit local key discovery (manual .env/environment keys always win!)
    discovered_names: list[str] = []
    discovered_values: dict[str, str] = {}
    warnings: list[str] = []
    saved_env_keys: list[str] = []
    if discover_keys:
        if config_dir is None:
            raw_cd = _val("CONFIG_DIR")
            config_dir = Path(raw_cd) if raw_cd else None
        if config_dir is None:
            warnings.append("Key discovery requested, but no CONFIG_DIR was provided.")
        else:
            discover_targets = set(selected_services) if selected_services is not None else {"radarr", "sonarr", "prowlarr", "sabnzbd"}
            if not (extras["bazarr_link"] or extras["bazarr_defaults"]):
                discover_targets.discard("bazarr")
            elif selected_services is None or "bazarr" in selected_services:
                discover_targets.add("bazarr")
            raw_disc, _raw_names, disc_warns = discover_local_api_keys(
                config_dir,
                services=discover_targets,
                authorized_root=authorized_config_root,
            )
            warnings.extend(disc_warns)
            for k, v in raw_disc.items():
                if not _val(k):
                    discovered_values[k] = v
                    discovered_names.append(k)

    def _key(key_name: str) -> str:
        return _val(key_name) or discovered_values.get(key_name, "")

    def _app_url(key_prefix: str, default_host: str, port: int, internal_port: int) -> str:
        # With --loopback, host-side connections ALWAYS target 127.0.0.1:<configured host port>
        # (never leaking container-only hostnames or non-loopback URLs). Without --loopback,
        # explicit *_URL wins over the default in-container service port (never host-remapped port).
        if use_loopback:
            return f"http://127.0.0.1:{port}"
        return _val(f"{key_prefix}_URL") or f"http://{default_host}:{internal_port}"

    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    configured: list[str] = []
    next_steps: list[str] = []
    preset_backup_saved = False

    sab_url = "http://sabnzbd:8080" if force_internal_urls else (_val("SABNZBD_URL") or "http://sabnzbd:8080")
    sab_host_parsed, _sab_p_parsed, _sab_ssl_parsed = _parse_host_port(sab_url, "sabnzbd", 8080)
    sab_internal_host = sab_host_parsed.lower() if sab_host_parsed.lower() in INTERNAL_SERVICE_HOSTS else ""
    sab_key = _key("SABNZBD_API_KEY") if _svc_enabled("sabnzbd") else ""
    jf_url = "http://jellyfin:8096" if force_internal_urls else (_val("JELLYFIN_URL") or "http://jellyfin:8096")
    jf_key = _key("JELLYFIN_API_KEY") if _svc_enabled("jellyfin") else ""

    if not jf_key and (_svc_enabled("radarr") or _svc_enabled("sonarr")) and (_key("RADARR_API_KEY") or _key("SONARR_API_KEY")):
        if profiles is not None:
            next_steps.append(_msg("jellyfin_manual", "en"))

    # 0. Read-only Jellyfin library real-time monitoring inspection (opt-in mutation only)
    jellyfin_libraries: dict[str, Any] = {
        "status": "skipped",
        "libraries": [],
        "disabled_count": 0,
        "unknown_count": 0,
        "missing_movie_library": None,
        "missing_tv_library": None,
    }
    if _svc_enabled("jellyfin") and jf_key and (use_loopback or _val("JELLYFIN_URL")):
        raw_jf_url = _app_url("JELLYFIN", "jellyfin", ports["jellyfin"], DEFAULT_SERVICE_PORTS["jellyfin"])
        try:
            jf_api_url = _validate_service_url(raw_jf_url, use_loopback=use_loopback, label="jellyfin")
        except ValueError as exc:
            errors.append(str(exc))
            jellyfin_libraries["status"] = "unavailable"
        else:
            try:
                ja, jw, je, jns, jf_sum = _plan_and_apply_jellyfin_libraries(
                    base_url=jf_api_url,
                    api_key=jf_key,
                    enable_realtime_monitor=bool(enable_jellyfin_realtime_monitor),
                    apply=apply,
                    client=client,
                    timeout=timeout_val,
                )
                actions.extend(ja)
                warnings.extend(jw)
                errors.extend(je)
                next_steps.extend(jns)
                jellyfin_libraries = jf_sum
            except Exception as exc:
                err_name = type(exc).__name__
                msg = f"jellyfin: {err_name}"
                if enable_jellyfin_realtime_monitor:
                    errors.append(msg)
                else:
                    warnings.append(msg)
                jellyfin_libraries["status"] = "unavailable"
    elif _svc_enabled("jellyfin") and not jf_key and (use_loopback or _val("JELLYFIN_URL")):
        jellyfin_libraries["status"] = "skipped_no_key"

    # 1. Optional SABnzbd safe first-run presets (runs BEFORE dependent *arr download-client links!)
    #    Zero Usenet servers; additive host_whitelist ('sabnzbd') and missing categories must precede
    #    Radarr/Sonarr POST /api/v3/downloadclient on fresh stacks.
    sab_prereq_error = ""
    sab_host_whitelist_missing = ""
    want_sab_whitelist_opt = include_conservative or (extras["sab_allow_internal_host"] and bool(sab_internal_host))
    if want_sab_presets and _svc_enabled("sabnzbd"):
        sab_explicit = bool(sab_key or (not force_internal_urls and _val("SABNZBD_URL")) or (profiles is not None and "usenet" in profiles))
        if sab_explicit:
            if not sab_key:
                actions.append(
                    {
                        "service": "sabnzbd",
                        "kind": "preset",
                        "target": "sabnzbd",
                        "status": "skipped",
                        "detail": "SABNZBD_API_KEY not set",
                    }
                )
            else:
                raw_s_url = _app_url("SABNZBD", "sabnzbd", ports["sabnzbd"], DEFAULT_SERVICE_PORTS["sabnzbd"])
                try:
                    s_url = _validate_service_url(raw_s_url, use_loopback=use_loopback, label="sabnzbd")
                except ValueError as exc:
                    errors.append(str(exc))
                    if apply and want_sab_whitelist_opt:
                        sab_prereq_error = "invalid SABnzbd URL"
                else:
                    if "sabnzbd" not in configured:
                        configured.append("sabnzbd")
                    try:
                        sa, se, s_bk = bp.plan_and_apply_sabnzbd_presets(
                            base_url=s_url,
                            api_key=sab_key,
                            preset_lang=clean_preset_lang,
                            movies_category=movies_category,
                            tv_category=tv_category,
                            apply=apply,
                            client=client,
                            timeout=timeout_val,
                            backup_file=preset_backup_file if apply else None,
                            include_conservative=include_conservative,
                            sab_low_impact=extras["sab_low_impact"],
                            sab_safety=extras["sab_safety"],
                            sab_allow_internal_host=bool(extras["sab_allow_internal_host"] and sab_internal_host),
                            sab_internal_host=sab_internal_host or "sabnzbd",
                        )
                        actions.extend(sa)
                        errors.extend(se)
                        if s_bk and preset_backup_file is not None:
                            preset_backup_saved = True
                        if apply and want_sab_whitelist_opt and se:
                            prereq_targets = {
                                "version_check",
                                "misc",
                                "categories",
                                "misc.host_whitelist",
                                f"category.{movies_category}",
                                f"category.{tv_category}",
                            }
                            if any(a.get("status") == "error" and a.get("target") in prereq_targets for a in sa):
                                sab_prereq_error = "SABnzbd host_whitelist/category/backup prerequisite failed"
                    except Exception as exc:
                        err_name = type(exc).__name__
                        errors.append(f"sabnzbd: {err_name}")
                        if apply and want_sab_whitelist_opt:
                            sab_prereq_error = f"SABnzbd preset exception ({err_name})"

    # Read-only bp82r guard: when preset=none and --sab-allow-internal-host is OFF, inspect SABnzbd
    # host_whitelist before Radarr/Sonarr POST /api/v3/downloadclient (zero mutation, never adds '*').
    if (
        not want_sab_whitelist_opt
        and _svc_enabled("sabnzbd")
        and sab_key
        and sab_internal_host
        and (_svc_enabled("radarr") or _svc_enabled("sonarr"))
        and (use_loopback or _val("SABNZBD_URL"))
    ):
        raw_s_chk_url = _app_url("SABNZBD", "sabnzbd", ports["sabnzbd"], DEFAULT_SERVICE_PORTS["sabnzbd"])
        try:
            s_chk_url = _validate_service_url(raw_s_chk_url, use_loopback=use_loopback, label="sabnzbd")
        except ValueError:
            s_chk_url = ""
        if s_chk_url:
            q_chk = urllib.parse.urlencode({"mode": "get_config", "section": "misc", "output": "json", "apikey": sab_key})
            st_chk, obj_chk, err_chk = client.request(
                "GET",
                f"{s_chk_url}/api?{q_chk}",
                timeout=timeout_val,
                service="sabnzbd",
                max_retries=0,
                allow_redirects=False,
                disable_proxy=True,
            )
            misc_chk = obj_chk.get("config", {}).get("misc", {}) if (err_chk is None and st_chk == 200 and isinstance(obj_chk, dict)) else None
            if isinstance(misc_chk, dict) and "host_whitelist" in misc_chk:
                raw_wl = misc_chk.get("host_whitelist")
                wl_items = [str(x).strip().lower() for x in raw_wl if str(x).strip()] if isinstance(raw_wl, list) else [
                    p.strip().lower() for p in str(raw_wl or "").split(",") if p.strip()
                ]
                if "*" in wl_items:
                    warnings.append("SABnzbd host_whitelist currently contains '*' (preserved; consider restricting to exact internal hostnames).")
                elif sab_internal_host not in wl_items:
                    sab_host_whitelist_missing = sab_internal_host
                    next_steps.append(_msg("sab_whitelist_missing", "en", host=sab_internal_host))

    # 2. Radarr & Sonarr (existing v1 contract preserved)
    radarr_key = _key("RADARR_API_KEY") if _svc_enabled("radarr") else ""
    sonarr_key = _key("SONARR_API_KEY") if _svc_enabled("sonarr") else ""

    for app, key_prefix, default_port, root_path, category, api_key in (
        ("radarr", "RADARR", ports["radarr"], movies_root, movies_category, radarr_key),
        ("sonarr", "SONARR", ports["sonarr"], tv_root, tv_category, sonarr_key),
    ):
        if not _svc_enabled(app):
            continue
        raw_url = _app_url(key_prefix, app, default_port, DEFAULT_SERVICE_PORTS[app]) if (use_loopback or _val(f"{key_prefix}_URL") or (profiles is not None and api_key)) else ""
        if not (raw_url and api_key):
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
        try:
            url = _validate_service_url(raw_url, use_loopback=use_loopback, label=app)
        except ValueError as exc:
            errors.append(str(exc))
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
                timeout=timeout_val,
                sab_prereq_error=sab_prereq_error,
                sab_host_whitelist_missing=sab_host_whitelist_missing,
                arr_remove_completed=extras["arr_remove_completed"],
                arr_remove_failed=extras["arr_remove_failed"],
                preset_backup_file=preset_backup_file if apply else None,
            )
            if any(x.get("kind") == "preset_backup" and x.get("status") == "saved" for x in a):
                preset_backup_saved = True
                a = [x for x in a if x.get("kind") != "preset_backup"]
            actions.extend(a)
            errors.extend(e)
            if want_arr_presets:
                pa, pe, p_bk = bp.plan_and_apply_arr_presets(
                    app=app,
                    base_url=url,
                    api_key=api_key,
                    preset_lang=clean_preset_lang,
                    apply=apply,
                    client=client,
                    timeout=timeout_val,
                    backup_file=preset_backup_file if apply else None,
                    include_conservative=include_conservative,
                    jellyfin_id_naming=extras["jellyfin_id_naming"],
                    delay_minutes=extras["delay_minutes"],
                    delay_bypass_cf_score=extras["delay_bypass_cf_score"],
                    arr_auto_unmonitor=extras["arr_auto_unmonitor"],
                    arr_delete_empty_folders=extras["arr_delete_empty_folders"],
                )
                actions.extend(pa)
                errors.extend(pe)
                if p_bk and preset_backup_file is not None:
                    preset_backup_saved = True
        except Exception as exc:  # isolate unexpected failure per app
            errors.append(f"{app}: {type(exc).__name__}")

    # 3. Prowlarr -> Radarr / Sonarr app connections ONLY (ZERO indexers!)
    prowlarr_key = _key("PROWLARR_API_KEY") if _svc_enabled("prowlarr") else ""
    prowlarr_explicit = bool(prowlarr_key or (not force_internal_urls and _val("PROWLARR_URL")) or (profiles is not None and "usenet" in profiles))
    if _svc_enabled("prowlarr") and prowlarr_explicit:
        raw_p_url = _app_url("PROWLARR", "prowlarr", ports["prowlarr"], DEFAULT_SERVICE_PORTS["prowlarr"])
        if not prowlarr_key:
            actions.append(
                {
                    "service": "prowlarr",
                    "kind": "service",
                    "target": "prowlarr",
                    "status": "skipped",
                    "detail": "PROWLARR_API_KEY not set",
                }
            )
        else:
            try:
                p_url = _validate_service_url(raw_p_url, use_loopback=use_loopback, label="prowlarr")
            except ValueError as exc:
                errors.append(str(exc))
            else:
                p_targets: list[tuple[str, str, str]] = []
                if _svc_enabled("radarr"):
                    p_targets.append(("radarr", "http://radarr:7878", radarr_key))
                if _svc_enabled("sonarr"):
                    p_targets.append(("sonarr", "http://sonarr:8989", sonarr_key))
                if p_targets:
                    configured.append("prowlarr")
                    try:
                        pa, pe = _plan_and_apply_prowlarr(
                            base_url=p_url,
                            api_key=prowlarr_key,
                            prowlarr_internal_url="http://prowlarr:9696",
                            targets=p_targets,
                            apply=apply,
                            client=client,
                            timeout=timeout_val,
                            prowlarr_anime_categories=extras["prowlarr_anime_categories"],
                            preset_backup_file=preset_backup_file if apply else None,
                        )
                        if any(x.get("kind") == "preset_backup" and x.get("status") == "saved" for x in pa):
                            preset_backup_saved = True
                            pa = [x for x in pa if x.get("kind") != "preset_backup"]
                        actions.extend(pa)
                        errors.extend(pe)
                        next_steps.append(_msg("prowlarr_indexers_note", "en"))
                    except Exception as exc:
                        errors.append(f"prowlarr: {type(exc).__name__}")

    # 4. Seerr & Maintainerr stay guided manual steps; Bazarr wires Radarr/Sonarr ONLY when opted in
    if profiles is not None and "requests" in profiles:
        actions.append(
            {
                "service": "seerr",
                "kind": "integration",
                "target": "seerr",
                "status": "manual_step_required",
                "detail": _msg("seerr_manual", "en"),
            }
        )
        next_steps.append(_msg("seerr_manual", "en"))
    if profiles is not None and "retention" in profiles:
        actions.append(
            {
                "service": "maintainerr",
                "kind": "integration",
                "target": "maintainerr",
                "status": "manual_step_required",
                "detail": _msg("maintainerr_manual", "en"),
            }
        )
        next_steps.append(_msg("maintainerr_manual", "en"))
    if (extras["bazarr_link"] or extras["bazarr_defaults"]) and _svc_enabled("bazarr"):
        bazarr_key = _key("BAZARR_API_KEY")
        if not bazarr_key:
            actions.append(
                {
                    "service": "bazarr",
                    "kind": "integration" if extras["bazarr_link"] else "preset",
                    "target": "bazarr",
                    "status": "skipped",
                    "detail": "BAZARR_API_KEY not set",
                }
            )
        else:
            raw_b_url = _app_url("BAZARR", "bazarr", ports["bazarr"], DEFAULT_SERVICE_PORTS["bazarr"])
            try:
                b_url = _validate_service_url(raw_b_url, use_loopback=use_loopback, label="bazarr")
            except ValueError as exc:
                errors.append(str(exc))
            else:
                if extras["bazarr_link"]:
                    b_targets: list[tuple[str, str, str]] = []
                    if _svc_enabled("radarr"):
                        b_targets.append(("radarr", "http://radarr:7878", radarr_key))
                    if _svc_enabled("sonarr"):
                        b_targets.append(("sonarr", "http://sonarr:8989", sonarr_key))
                    if b_targets:
                        if "bazarr" not in configured:
                            configured.append("bazarr")
                        try:
                            ba, be, b_bk = bp.plan_and_apply_bazarr_links(
                                base_url=b_url,
                                api_key=bazarr_key,
                                targets=b_targets,
                                apply=apply,
                                client=client,
                                timeout=timeout_val,
                                backup_file=preset_backup_file if apply else None,
                            )
                            actions.extend(ba)
                            errors.extend(be)
                            if b_bk and preset_backup_file is not None:
                                preset_backup_saved = True
                        except Exception as exc:
                            errors.append(f"bazarr: {type(exc).__name__}")
                if extras["bazarr_defaults"]:
                    if "bazarr" not in configured:
                        configured.append("bazarr")
                    try:
                        bda, bde, bd_bk = bp.plan_and_apply_bazarr_defaults(
                            base_url=b_url,
                            api_key=bazarr_key,
                            apply=apply,
                            client=client,
                            timeout=timeout_val,
                            backup_file=preset_backup_file if apply else None,
                        )
                        actions.extend(bda)
                        errors.extend(bde)
                        if bd_bk and preset_backup_file is not None:
                            preset_backup_saved = True
                    except Exception as exc:
                        errors.append(f"bazarr: {type(exc).__name__}")
    elif profiles is not None and "media-management" in profiles:
        actions.append(
            {
                "service": "bazarr",
                "kind": "integration",
                "target": "bazarr",
                "status": "manual_step_required",
                "detail": _msg("bazarr_manual", "en"),
            }
        )
        next_steps.append(_msg("bazarr_manual", "en"))

    # Optional explicit save of newly discovered keys into target 0600 .env
    if apply and save_discovered_env and discovered_values and env_file_path is not None:
        try:
            saved_env_keys = save_discovered_keys_to_env(env_file_path, discovered_values, env)
        except (OSError, ValueError) as exc:
            errors.append(f"save_discovered_env: {sanitize_text(exc)}")

    return {
        "ok": len(errors) == 0,
        "dry_run": not apply,
        "preset_profile": clean_preset,
        "preset_lang": clean_preset_lang,
        "enable_jellyfin_realtime_monitor": bool(enable_jellyfin_realtime_monitor),
        "jellyfin_id_naming": extras["jellyfin_id_naming"],
        "delay_minutes": extras["delay_minutes"],
        "delay_bypass_cf_score": extras["delay_bypass_cf_score"],
        "arr_auto_unmonitor": extras["arr_auto_unmonitor"],
        "arr_delete_empty_folders": extras["arr_delete_empty_folders"],
        "arr_remove_completed": extras["arr_remove_completed"],
        "arr_remove_failed": extras["arr_remove_failed"],
        "prowlarr_anime_categories": extras["prowlarr_anime_categories"],
        "sab_low_impact": extras["sab_low_impact"],
        "sab_safety": extras["sab_safety"],
        "sab_allow_internal_host": extras["sab_allow_internal_host"],
        "bazarr_link": extras["bazarr_link"],
        "bazarr_defaults": extras["bazarr_defaults"],
        "preset_backup_saved": preset_backup_saved,
        "configured_services": configured,
        "discovered_key_names": sorted(discovered_names),
        "saved_env_key_names": saved_env_keys,
        "jellyfin_libraries": jellyfin_libraries,
        "actions": actions,
        "warnings": warnings,
        "errors": errors,
        "next_steps": next_steps,
    }


def _localize_note(text: str, lang: str) -> str:
    if lang != "de" or not text:
        return text
    for key in ("seerr_manual", "bazarr_manual", "maintainerr_manual", "jellyfin_manual", "jellyfin_realtime_note", "jellyfin_library_missing_note", "prowlarr_indexers_note"):
        if text == _MESSAGES["en"][key]:
            return _MESSAGES["de"][key]
    out = text
    out = re.sub(
        r"^SABnzbd host_whitelist does not include '([^']+)'\. Add '\1' under SABnzbd Config -> Special -> host_whitelist \(keep host checking ON, never '\*'\), or opt in via --sab-allow-internal-host / --preset conservative \(fresh SABnzbd also needs 'movies'/'tv' categories\)\.$",
        r"SABnzbd host_whitelist enthält '\1' nicht. '\1' lokal unter SABnzbd Config -> Special -> host_whitelist ergänzen (Host-Prüfung aktiv lassen, niemals '*') oder Opt-in --sab-allow-internal-host / --preset conservative nutzen (frisches SABnzbd benötigt zusätzlich Kategorien 'movies'/'tv').",
        out,
    )
    out = out.replace(
        "SABnzbd host_whitelist currently contains '*' (preserved; consider restricting to exact internal hostnames).",
        "SABnzbd host_whitelist enthält derzeit '*' (beibehalten; idealerweise auf exakte interne Hostnamen einschränken).",
    )
    out = out.replace("(0 subtitle providers)", "(0 Untertitel-Provider)")
    # Deterministic German translations for safe structured HTTP errors & discovery warnings
    replacements = (
        ("EnableRealtimeMonitor=false (local drives: enable; NFS/SMB: manual/12h fallback)", "EnableRealtimeMonitor=false (lokale Laufwerke: aktivieren; NFS/SMB: manuell/12h-Fallback)"),
        ("EnableRealtimeMonitor: false -> true (existing LibraryOptions preserved; local drives only)", "EnableRealtimeMonitor: false -> true (bestehende LibraryOptions erhalten; nur lokale Laufwerke)"),
        ("EnableRealtimeMonitor: false -> true (existing LibraryOptions preserved)", "EnableRealtimeMonitor: false -> true (bestehende LibraryOptions erhalten)"),
        ("EnableRealtimeMonitor unavailable in API response (left unchanged)", "EnableRealtimeMonitor nicht in API-Antwort enthalten (unverändert)"),
        ("missing ItemId (left unchanged)", "ItemId fehlt (unverändert)"),
        ("library configured yet (enable Real-time monitoring for local drives; NFS/SMB: manual/12h fallback)", "Bibliothek angelegt (für lokale Laufwerke Echtzeitüberwachung aktivieren; NFS/SMB: manuell/12h-Fallback)"),
        ("folder is not writable by container user", "Ordner ist für den Container-Benutzer nicht beschreibbar"),
        ("SABnzbd host_whitelist rejected hostname 'sabnzbd'", "SABnzbd host_whitelist hat den Hostnamen 'sabnzbd' abgelehnt"),
        ("configured category missing in download client", "konfigurierte Kategorie fehlt im Download-Client"),
        ("connection test failed (verify SABnzbd host_whitelist, URL, and API key)", "Verbindungstest fehlgeschlagen (SABnzbd host_whitelist, URL und API-Key prüfen)"),
        ("authentication rejected", "Authentifizierung abgelehnt"),
        ("already exists", "bereits vorhanden"),
        ("existing naming settings preserved", "bestehende Benennungseinstellungen beibehalten"),
        ("preserved: ", "beibehalten: "),
        ("expected major ", "erwartete Hauptversion "),
        (", found ", ", gefunden "),
        ("preset backup failed (", "Preset-Backup fehlgeschlagen ("),
        ("); refusing mutations", "); Änderungen verweigert"),
        ("unexpected misc config response", "unerwartete Antwort für misc-Konfiguration"),
        ("blocked by failed SABnzbd preset prerequisite (", "blockiert wegen fehlgeschlagener SABnzbd-Preset-Voraussetzung ("),
        ("SABnzbd host_whitelist/category/backup prerequisite failed", "SABnzbd-Voraussetzung (host_whitelist/Kategorie/Backup) fehlgeschlagen"),
        ("invalid SABnzbd URL", "ungültige SABnzbd-URL"),
        ("ambiguous or missing default delay profile", "mehrdeutiges oder fehlendes Standard-Delay-Profil"),
        ("existing delay profile preserved", "bestehendes Delay-Profil beibehalten"),
        ("(torrent setting preserved)", "(Torrent-Einstellung unverändert)"),
        ("ambiguous existing SABnzbd clients", "mehrdeutige bestehende SABnzbd-Clients"),
        ("ambiguous existing Sonarr application", "mehrdeutige bestehende Sonarr-Anwendung"),
        ("cleanup flags: ", "Cleanup-Flags: "),
        ("preserved existing animeSyncCategories=", "bestehende animeSyncCategories beibehalten: "),
        ("readback failed (", "Readback fehlgeschlagen ("),
        ("readback mismatch on ", "Readback-Abweichung bei "),
        ("readback mismatch for ", "Readback-Abweichung bei "),
    )
    for src, dst in replacements:
        out = out.replace(src, dst)
    out = re.sub(r"^([A-Z0-9_]+) or ([A-Z0-9_]+) not set$", r"\1 oder \2 nicht gesetzt", out)
    out = re.sub(r"^([A-Z0-9_]+) not set$", r"\1 nicht gesetzt", out)
    out = re.sub(r"^([a-z]+): failed reading ([^(]+) \((.+)\)$", r"\1: Lesefehler bei \2 (\3)", out)
    out = re.sub(r"^([a-z]+): failed creating ([a-z_]+) '([^']+)' \((.+)\)$", r"\1: Fehler beim Anlegen von \2 '\3' (\4)", out)
    out = re.sub(r"^([a-z]+): failed updating ([^(]+) \((.+)\)$", r"\1: Fehler beim Aktualisieren von \2 (\3)", out)
    out = re.sub(r"^no '([^']+)' ", r"keine '\1'-", out)
    out = re.sub(
        r"^unexpected owner uid=(\d+) \(mapped into local subuid range ([^;]+); likely rootless Docker user-namespace mapping — owner check stays fail-closed; enter API keys locally in 0600 \.env\): (.+)$",
        r"unerwarteter Eigentümer uid=\1 (liegt im lokalen Subuid-Bereich \2; wahrscheinlich Rootless-Docker-User-Namespace — Eigentümerprüfung bleibt fail-closed; API-Keys lokal in 0600-.env eintragen): \3",
        out,
    )
    out = re.sub(
        r"^unexpected owner uid=(\d+) \(expected (\d+) or 0\): (.+)$",
        r"unerwarteter Eigentümer uid=\1 (erwartet \2 oder 0): \3",
        out,
    )
    out = re.sub(
        r"^permission denied \(([A-Z]+)\) reading (.+) \(likely rootless Docker subuid ownership or restrictive 0600 mode; enter API keys locally in 0600 \.env, never chmod 777\)$",
        r"Zugriff verweigert (\1) beim Lesen von \2 (wahrscheinlich Rootless-Docker-Subuid-Besitz oder restriktiver 0600-Modus; API-Keys lokal in 0600-.env eintragen, niemals chmod 777)",
        out,
    )
    out = re.sub(r"^refused symlink: (.+)$", r"Symlink verweigert: \1", out)
    out = re.sub(r"^not a directory: (.+)$", r"kein Verzeichnis: \1", out)
    # Linear O(n) parse avoids polynomial backtracking (CodeQL py/polynomial-redos #17).
    cfg_prefix = "CONFIG_DIR "
    cfg_sep = " is outside authorized root "
    cfg_suffix = "; key discovery refused."
    if out.startswith(cfg_prefix) and out.endswith(cfg_suffix):
        cfg_body = out[len(cfg_prefix) : -len(cfg_suffix)]
        sep_idx = cfg_body.rfind(cfg_sep)
        if sep_idx > 0 and (sep_idx + len(cfg_sep)) < len(cfg_body):
            cfg_val = cfg_body[:sep_idx]
            root_val = cfg_body[sep_idx + len(cfg_sep) :]
            out = (
                f"CONFIG_DIR {cfg_val} liegt außerhalb des autorisierten Root-Verzeichnisses "
                f"{root_val}; Key-Discovery verweigert."
            )
    out = re.sub(
        r"^Key discovery requested, but no CONFIG_DIR was provided\.$",
        r"Key-Discovery angefordert, aber kein CONFIG_DIR angegeben.",
        out,
    )
    parse_replacements = (
        ("XML DTD or ENTITY declarations are forbidden", "XML-DTD- oder ENTITY-Deklarationen sind verboten"),
        ("invalid XML encoding", "ungültige XML-Zeichenkodierung"),
        ("invalid XML syntax", "ungültige XML-Syntax"),
        ("unexpected XML root tag", "unerwartetes XML-Root-Tag"),
        ("missing <ApiKey>", "<ApiKey> fehlt"),
        ("API key format rejected", "API-Key-Format abgelehnt"),
        ("invalid UTF-8 in sabnzbd.ini", "ungültiges UTF-8 in sabnzbd.ini"),
        ("missing api_key", "api_key fehlt"),
        ("SABnzbd API key format rejected", "SABnzbd-API-Key-Format abgelehnt"),
        ("invalid UTF-8 in config.yaml", "ungültiges UTF-8 in config.yaml"),
        ("missing auth.apikey", "auth.apikey fehlt"),
        ("Bazarr API key format rejected", "Bazarr-API-Key-Format abgelehnt"),
    )
    for src, dst in parse_replacements:
        out = out.replace(src, dst)
    out = re.sub(
        r"Host port conflict on port (\d+): shared by ([^()]+) \(([^)]+)\)\. Assign a unique host port to each selected service \(internal container ports stay unchanged\)\.",
        r"Host-Port-Konflikt auf Port \1: doppelt belegt durch \2 (\3). Jeder ausgewählte Dienst benötigt einen eindeutigen Host-Port (interne Container-Ports bleiben unverändert).",
        out,
    )
    return out


def _print_human_report(report: dict[str, Any], *, lang: str) -> None:
    print(_msg("title", lang))
    print(_msg("mode_dry" if report["dry_run"] else "mode_apply", lang))
    if report.get("discovered_key_names"):
        print(_msg("discovered", lang, count=len(report["discovered_key_names"])))
    if report.get("saved_env_key_names"):
        print(_msg("saved_env", lang, count=len(report["saved_env_key_names"])))
    if report.get("preset_profile", "none") != "none":
        print(_msg("preset_info", lang, profile=report["preset_profile"], lang=report.get("preset_lang", "en")))
    if report.get("preset_backup_saved"):
        print(_msg("preset_backup", lang))
    print(_msg("actions", lang))
    for act in report.get("actions", []):
        detail = f" — {_localize_note(act['detail'], lang)}" if act.get("detail") else ""
        print(f"  - [{act['status']}] {act['service']} {act['kind']} {act['target']}{detail}")
    if report.get("warnings"):
        print(_msg("warnings", lang))
        for w in report["warnings"]:
            print(f"  [WARN] {w}")
    if report.get("errors"):
        print(_msg("errors", lang))
        for e in report["errors"]:
            print(f"  [ERROR] {e}", file=sys.stderr)
    if report.get("next_steps"):
        print(_msg("next_steps", lang))
        for idx, step in enumerate(report["next_steps"], 1):
            print(f"  {idx}. {_localize_note(step, lang)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Optional idempotent local API bootstrap helper v2 (dry-run by default).")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--state-file", type=Path, default=None, help="Optional installer state JSON for profile scoping & recovery gate.")
    parser.add_argument("--profiles", default=None, help="Optional comma-separated Compose profiles to scope API calls.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect and print planned changes only (default).")
    parser.add_argument("--apply", action="store_true", help="Apply missing local links (non-interactive requires --yes).")
    parser.add_argument("--yes", "-y", action="store_true", help="Confirm non-interactive --apply.")
    parser.add_argument("--loopback", action="store_true", help="Connect to services strictly on http://127.0.0.1:<port> (port priority: env var > --env-file > default; in-container URLs stay internal).")
    parser.add_argument("--discover-keys", action="store_true", help="Opt-in: safely read service-generated API keys under --config-dir (manual .env keys always win).")
    parser.add_argument("--config-dir", type=Path, default=None, help="Explicit CONFIG_DIR for --discover-keys.")
    parser.add_argument("--authorized-config-root", type=Path, default=None, help="Optional parent root boundary that --config-dir must reside within.")
    parser.add_argument("--save-discovered-env", action="store_true", help="Opt-in with --apply: persist newly discovered empty keys into 0600 --env-file.")
    parser.add_argument("--movies-root", default="/data/media/movies")
    parser.add_argument("--tv-root", default="/data/media/tv")
    parser.add_argument("--movies-category", default="movies")
    parser.add_argument("--tv-category", default="tv")
    parser.add_argument("--tags", default="keep,favorite,protected", help="Comma-separated protection tags.")
    parser.add_argument("--preset", choices=("none", "conservative"), default="none", help="Opt-in safe first-run preset profile for Radarr 7.x / Sonarr 4.x / SABnzbd 5.x (default: none).")
    parser.add_argument("--preset-lang", choices=("en", "de"), default="en", help="Locale preference for optional --preset (default: en).")
    parser.add_argument("--jellyfin-id-naming", action="store_true", help="Opt-in: use Jellyfin ID tags ([imdbid-]/[tvdbid-]) in Radarr/Sonarr naming when untouched.")
    parser.add_argument("--delay-minutes", type=int, default=0, help="Opt-in: set default Usenet delay profile in minutes (15..1440, e.g. 180; 0 disables; preserves torrent settings verbatim).")
    parser.add_argument("--delay-bypass-cf-score", type=int, default=0, help="Opt-in (requires --delay-minutes > 0): enable bypassIfAboveCustomFormatScore with minimumCustomFormatScore (1..100000; preserves torrent settings verbatim).")
    parser.add_argument("--arr-auto-unmonitor", action="store_true", help="Opt-in (separate): enable autoUnmonitorPreviouslyDownloaded* on Radarr/Sonarr when still false.")
    parser.add_argument("--arr-delete-empty-folders", action="store_true", help="Opt-in (separate): enable deleteEmptyFolders on Radarr/Sonarr when still false (empty folders only; no immediate scan/delete).")
    parser.add_argument("--arr-remove-completed", action="store_true", help="Opt-in (separate): set removeCompletedDownloads=true on Radarr/Sonarr SABnzbd client (default false; preserves debugging history when off).")
    parser.add_argument("--arr-remove-failed", action="store_true", help="Opt-in (separate): set removeFailedDownloads=true on Radarr/Sonarr SABnzbd client (default false; preserves failed-job diagnostics when off).")
    parser.add_argument("--prowlarr-anime-categories", action="store_true", help="Opt-in (separate): set Sonarr animeSyncCategories=[5070] in Prowlarr 3.x (0 indexers created; never overwrites customized anime categories).")
    parser.add_argument("--sab-low-impact", action="store_true", help="Opt-in (separate): apply verified SABnzbd 5.x low-impact/safety misc allowlist (ignore_samples, no_dupes=2 pause, no_smart_dupes=2 pause, pause_on_post_processing, nice, ionice).")
    parser.add_argument("--sab-safety", action="store_true", help="Opt-in (separate): verify/enforce portable SABnzbd 5.x integrity/safety defaults (safe_postproc, sfv_check, fail_hopeless_jobs, deobfuscate_final_filenames, enable_recursive, enable_par_cleanup, flat_unpack=0, folder_rename, direct_unpack=0).")
    parser.add_argument("--sab-allow-internal-host", action="store_true", help="Opt-in (separate): add exact internal SABnzbd hostname (e.g. 'sabnzbd') additively to host_whitelist (never '*', keeps host checking ON, 0600 backup).")
    parser.add_argument("--bazarr-link", action="store_true", help="Opt-in (separate): link Bazarr 1.x to Radarr/Sonarr internal URLs only (0 subtitle providers, 0 profiles, 0600 backup, readback-verified).")
    parser.add_argument("--bazarr-defaults", action="store_true", help="Opt-in (separate): apply safe provider-free Bazarr 1.x general defaults (auto_update=false, utf8_encode, use_embedded_subs, embedded_subs_show_desired, use_scenename, adaptive_searching, subfolder=current, skip_hashing=false; 0 providers, 0 auth changes).")
    parser.add_argument("--preset-backup-file", type=Path, default=None, help="Path for 0600 non-secret pre-write preset backup snapshot (default: <env-dir>/runtime/bootstrap-presets-backup.json).")
    parser.add_argument("--enable-jellyfin-realtime-monitor", action="store_true", help="Opt-in with --apply: enable EnableRealtimeMonitor=true on existing Jellyfin movies/tvshows libraries for LOCAL filesystems only (not NFS/SMB; preserves other LibraryOptions).")
    parser.add_argument("--lang", choices=("en", "de"), default="en", help="Human summary language (JSON stays canonical English).")
    parser.add_argument("--human", action="store_true", help="Render human-readable summary instead of JSON.")
    parser.add_argument("--json", action="store_true", help="Render canonical English JSON (default).")
    args = parser.parse_args(argv)

    lang = args.lang
    apply_mode = bool(args.apply and not args.dry_run)

    # Check installer recovery journal when --state-file is explicitly supplied.
    state_profiles: set[str] | None = None
    if args.state_file is not None:
        state_path = args.state_file.resolve()
        rec_info = ic.read_recovery_state(state_path)
        rec_data = rec_info["data"] if rec_info["exists"] and not rec_info["corrupt"] and not rec_info["symlink"] else None
        if rec_info["symlink"] or rec_info["corrupt"] or (rec_data and rec_data.get("install_in_progress")):
            err = _msg("err_recovery", lang)
            if args.human and not args.json:
                print(err, file=sys.stderr)
            else:
                print(json.dumps({"ok": False, "dry_run": not apply_mode, "error": _msg("err_recovery", "en")}, indent=2))
            return 2
        if state_path.is_file() and not state_path.is_symlink():
            try:
                loaded_state = ic.load_config_file(state_path, ic.load_schema())
                state_profiles = set(loaded_state.get("profiles") or [])
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                err = f"Invalid state file: {sanitize_text(type(exc).__name__)}"
                print(json.dumps({"ok": False, "dry_run": not apply_mode, "error": err}, indent=2))
                return 2

    if args.profiles is not None:
        profile_scope: set[str] | None = {p.strip() for p in args.profiles.split(",") if p.strip()}
    else:
        profile_scope = state_profiles

    if args.env_file.is_symlink():
        err = f"Refusing symlink .env path: {args.env_file}"
        print(json.dumps({"ok": False, "dry_run": not apply_mode, "error": err}, indent=2))
        return 2

    if apply_mode and not args.yes:
        if sys.stdin.isatty() and args.human:
            try:
                ans = input(_msg("confirm_apply", lang)).strip().lower()
            except (EOFError, KeyboardInterrupt):
                print(_msg("aborted", lang))
                return 0
            valid_yes = ("y", "yes", "j", "ja") if lang == "de" else ("y", "yes")
            if ans not in valid_yes:
                print(_msg("aborted", lang))
                return 0
        else:
            err = _msg("err_yes", lang)
            if args.human and not args.json:
                print(err, file=sys.stderr)
            else:
                print(json.dumps({"ok": False, "dry_run": True, "error": _msg("err_yes", "en")}, indent=2))
            return 2

    env_vals = load_env_file(args.env_file)
    tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    any_preset_enabled = (
        args.preset != "none"
        or bool(args.jellyfin_id_naming)
        or args.delay_minutes > 0
        or args.delay_bypass_cf_score > 0
        or bool(args.arr_auto_unmonitor)
        or bool(args.arr_delete_empty_folders)
        or bool(args.arr_remove_completed)
        or bool(args.arr_remove_failed)
        or bool(args.prowlarr_anime_categories)
        or bool(args.sab_low_impact)
        or bool(args.sab_safety)
        or bool(args.sab_allow_internal_host)
        or bool(args.bazarr_link)
        or bool(args.bazarr_defaults)
    )
    backup_path = None
    if apply_mode and any_preset_enabled:
        backup_path = args.preset_backup_file or (args.env_file.resolve().parent / "runtime" / "bootstrap-presets-backup.json")
    try:
        report = run_bootstrap(
            env_vals,
            apply=apply_mode,
            movies_root=args.movies_root,
            tv_root=args.tv_root,
            movies_category=args.movies_category,
            tv_category=args.tv_category,
            tags=tags,
            use_loopback=args.loopback,
            profiles=profile_scope,
            discover_keys=bool(args.discover_keys),
            config_dir=args.config_dir,
            authorized_config_root=args.authorized_config_root,
            save_discovered_env=bool(args.save_discovered_env),
            env_file_path=args.env_file,
            preset_profile=args.preset,
            preset_lang=args.preset_lang,
            preset_backup_file=backup_path,
            enable_jellyfin_realtime_monitor=bool(args.enable_jellyfin_realtime_monitor),
            jellyfin_id_naming=bool(args.jellyfin_id_naming),
            delay_minutes=args.delay_minutes,
            delay_bypass_cf_score=args.delay_bypass_cf_score,
            arr_auto_unmonitor=bool(args.arr_auto_unmonitor),
            arr_delete_empty_folders=bool(args.arr_delete_empty_folders),
            arr_remove_completed=bool(args.arr_remove_completed),
            arr_remove_failed=bool(args.arr_remove_failed),
            prowlarr_anime_categories=bool(args.prowlarr_anime_categories),
            sab_low_impact=bool(args.sab_low_impact),
            sab_safety=bool(args.sab_safety),
            sab_allow_internal_host=bool(args.sab_allow_internal_host),
            bazarr_link=bool(args.bazarr_link),
            bazarr_defaults=bool(args.bazarr_defaults),
        )
    except ValueError as exc:
        err = sanitize_text(str(exc))
        if args.human and not args.json:
            print(_localize_note(err, lang), file=sys.stderr)
        else:
            print(json.dumps({"ok": False, "dry_run": not apply_mode, "error": err}, indent=2))
        return 2
    if args.human and not args.json:
        _print_human_report(report, lang=lang)
    else:
        print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
