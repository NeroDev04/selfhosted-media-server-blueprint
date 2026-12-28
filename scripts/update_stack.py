#!/usr/bin/env python3
"""Controlled, dry-run-default CLI container update workflow (Roadmap #5).

Design guarantees:
  - Strictly read-only dry-run by default (zero file writes, zero image pulls,
    zero lock/journal mutations, zero container restarts).
  - Operates ONLY on explicitly requested active services (--services ...).
  - Never uses floating tags (:latest, :stable, beta/nightly/dev), never runs
    blind ``docker image prune``, ``down -v``, or host OS (apt/dpkg) updates.
  - Reuses existing project modules without duplicating logic:
      * ``scripts/container_update_report.py`` (tag parsing/classification,
        arch resolution, Diun JSONL parsing, preflight checks, image extraction)
      * ``scripts/toolkit/installer_core.py`` (schema, state, Compose prefix,
        exclusive flock, recovery journal, atomic 0600 writes)
      * ``scripts/toolkit/installer_doctor.py`` (compose ps parsing, strict
        local HTTP health probes, one-shot list)
      * ``scripts/backup_configs.sh`` (mandatory verified SQLite-consistent
        pre-update backup excluding .env by default)
      * ``scripts/toolkit/http_client.py`` (secret-safe HTTP & text sanitizer)
      * ``scripts/toolkit/media_server_checks.py`` (active stream detection)
  - Requires explicit ``--apply`` + exact ``--confirm-plan <plan_sha256>``
    (plus ``--yes`` when non-interactive or typing CONFIRM interactively).
  - Re-validates the full plan under the shared exclusive flock before any
    mutation; fails closed on drift, active streams/downloads/imports,
    incomplete recovery state, missing mounts/backups/resources, symlinks,
    unknown candidates, downgrades, or platform mismatches.
  - Updates sequentially one service at a time with ``--no-deps --pull never``
    so sibling containers are never recreated unexpectedly.
  - Preserves previous local images and prints concrete DE/EN rollback steps
    (including DB-migration caution) on failure — never auto-downgrades or
    auto-restores databases blindly.
  - Never prints or stores secrets, API keys, tokens, or raw .env contents.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import container_update_report as cur  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402
from toolkit import installer_doctor as doctor  # noqa: E402
from toolkit.http_client import HttpClient, sanitize_text  # noqa: E402
from toolkit.installer_i18n import localize_message  # noqa: E402
from toolkit.media_server_checks import count_active_streams, count_sab_active_postproc  # noqa: E402

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_BLOCKED = 2

# Stateful services where minor/major updates carry explicit database migration risk.
STATEFUL_MIGRATION_SERVICES: frozenset[str] = frozenset(
    {
        "jellyfin",
        "radarr",
        "sonarr",
        "prowlarr",
        "bazarr",
        "seerr",
        "maintainerr",
        "sabnzbd",
        "beszel",
    }
)

# Strict safe character set for image references written into .env (no shell/quote chars).
_SAFE_IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9._/:@-]+$")
_IMAGE_REF_RE = re.compile(
    r"^(?P<repo>(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:[._/-][a-z0-9]+)*)"
    r"(?::(?P<tag>[A-Za-z0-9][A-Za-z0-9_.-]*))?"
    r"(?:@(?P<digest>sha256:[0-9a-f]{64}))?$"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_SAFE_SVC_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

_DOWNLOAD_CLIENT_PORTS: dict[str, tuple[str, int]] = {
    "radarr": ("RADARR_PORT", 7878),
    "sonarr": ("SONARR_PORT", 8989),
    "sabnzbd": ("SABNZBD_PORT", 8080),
}

_TEXT: dict[str, dict[str, str]] = {
    "en": {
        "title": "Controlled Container Update Plan",
        "dry_run": "Mode: DRY-RUN (read-only — zero files modified, zero images pulled, zero containers restarted)",
        "apply_mode": "Mode: APPLY (explicitly confirmed)",
        "plan_hash": "Plan SHA-256",
        "status_ready": "Status: READY (awaiting explicit confirmation)",
        "status_noop": "Status: NO-OP (all selected services already match target digest)",
        "status_blocked": "Status: BLOCKED (fail-closed — zero changes made)",
        "status_applied": "Status: COMPLETED (all planned services updated and verified)",
        "status_failed": "Status: FAILED (stopped immediately — manual review required)",
        "services": "Selected services",
        "blockers": "Blockers",
        "warnings": "Warnings",
        "risks": "Risks",
        "active_checks": "Active stream / queue checks",
        "backup": "Pre-update backup",
        "rollback": "Concrete rollback steps (NO automatic DB restore or downgrade)",
        "next_apply": "To apply ONLY this exact reviewed plan after verifying the details above:",
        "db_warning": (
            "DB-MIGRATION CAUTION: Never blindly restore SQLite databases if the new image already started "
            "and migrated schema. Check container logs and upstream release notes first; test any restore "
            "into an isolated directory with scripts/restore_from_backup.sh."
        ),
        "prompt": "Type CONFIRM to apply exact plan {hash}: ",
        "aborted": "Update cancelled before any changes were made.",
        "prev_preserved": "Previous local image preserved: {status}",
    },
    "de": {
        "title": "Kontrollierter Container-Update-Plan",
        "dry_run": "Modus: DRY-RUN (read-only — keine Dateien geändert, keine Images geladen, keine Container neu gestartet)",
        "apply_mode": "Modus: APPLY (explizit bestätigt)",
        "plan_hash": "Plan-SHA-256",
        "status_ready": "Status: BEREIT (wartet auf explizite Bestätigung)",
        "status_noop": "Status: NO-OP (alle gewählten Dienste entsprechen bereits dem Ziel-Digest)",
        "status_blocked": "Status: BLOCKIERT (fail-closed — keine Änderungen durchgeführt)",
        "status_applied": "Status: ABGESCHLOSSEN (alle geplanten Dienste aktualisiert und geprüft)",
        "status_failed": "Status: FEHLGESCHLAGEN (sofort gestoppt — manuelle Prüfung nötig)",
        "services": "Gewählte Dienste",
        "blockers": "Blocker",
        "warnings": "Warnungen",
        "risks": "Risiken",
        "active_checks": "Prüfung aktiver Streams / Queues",
        "backup": "Backup vor dem Update",
        "rollback": "Konkrete Rollback-Schritte (KEINE automatische DB-Rücksicherung / kein Downgrade)",
        "next_apply": "Um NUR diesen exakt geprüften Plan nach Prüfung anzuwenden:",
        "db_warning": (
            "DB-MIGRATIONS-HINWEIS: SQLite-Datenbanken niemals blind zurücksichern, falls das neue Image "
            "bereits gestartet ist und das Schema migriert hat. Zuerst Container-Logs und Release-Notes prüfen; "
            "Restore vorab in ein isoliertes Verzeichnis mit scripts/restore_from_backup.sh testen."
        ),
        "prompt": "CONFIRM eintippen, um exakt Plan {hash} anzuwenden: ",
        "aborted": "Update abgebrochen, bevor Änderungen vorgenommen wurden.",
        "prev_preserved": "Vorheriges lokales Image erhalten: {status}",
    },
}


def update_journal_path_for(state_output: Path) -> Path:
    """Sibling 0600 journal file tracking controlled container updates."""
    return state_output.parent / f"{state_output.name}.update-journal.json"


def _sha256_file_nofollow(path: Path) -> tuple[str, str]:
    """Hash a regular non-symlink file safely; return (hex_digest, error)."""
    if path.is_symlink():
        return "", f"symlink refused: {path}"
    if not path.is_file():
        return "", f"missing regular file: {path}"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        return "", f"unreadable file ({sanitize_text(type(exc).__name__)}): {path}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return "", f"not a regular file: {path}"
        h = hashlib.sha256()
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest(), ""
    finally:
        if fd >= 0:
            os.close(fd)


def read_update_journal(state_output: Path) -> dict[str, Any]:
    """Read sibling update journal without mutating or echoing secrets."""
    jpath = update_journal_path_for(state_output)
    if jpath.is_symlink():
        return {"exists": True, "symlink": True, "corrupt": False, "data": None, "path": str(jpath), "error": f"Update journal is a symlink (refused): {jpath}"}
    if not jpath.exists():
        return {"exists": False, "symlink": False, "corrupt": False, "data": None, "path": str(jpath), "error": ""}
    if not jpath.is_file():
        return {"exists": True, "symlink": False, "corrupt": True, "data": None, "path": str(jpath), "error": f"Update journal is not a regular file: {jpath}"}
    try:
        raw = jpath.read_text(encoding="utf-8")
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError("not an object")
        return {"exists": True, "symlink": False, "corrupt": False, "data": obj, "path": str(jpath), "error": ""}
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {"exists": True, "symlink": False, "corrupt": True, "data": None, "path": str(jpath), "error": f"Update journal unreadable/corrupt: {sanitize_text(type(exc).__name__)}"}


def extract_compose_image_spec(
    compose_text: str,
    service: str,
    env_vars: dict[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Return (env_var_name_or_None, resolved_image) for a Compose service."""
    in_services = False
    in_svc = False
    raw_image: str | None = None
    for line in compose_text.splitlines():
        if re.match(r"^services:\s*$", line):
            in_services = True
            continue
        if in_services and re.match(r"^[A-Za-z0-9_-]+:", line):
            in_services = False
            in_svc = False
            continue
        if not in_services:
            continue
        if re.match(rf"^  {re.escape(service)}:\s*$", line):
            in_svc = True
            continue
        if in_svc and re.match(r"^  [A-Za-z0-9_-]+:", line):
            in_svc = False
            continue
        if in_svc:
            m = re.match(r"^\s+image:\s*(\S+)\s*$", line)
            if m:
                raw_image = m.group(1)
                break
    if raw_image is None:
        return None, None
    env_lookup = env_vars or {}
    m_var = re.fullmatch(r"\$\{([A-Za-z0-9_]+):-([^}]+)\}", raw_image)
    if m_var:
        key, default = m_var.group(1), m_var.group(2)
        return key, (env_lookup.get(key) or default)
    m_bare = re.fullmatch(r"\$\{([A-Za-z0-9_]+)\}", raw_image)
    if m_bare:
        key = m_bare.group(1)
        return key, (env_lookup.get(key) or None)
    return None, raw_image


def parse_image_ref(raw_ref: str) -> dict[str, Any] | None:
    """Parse an image reference strictly; rejects whitespace, quotes, or shell metacharacters."""
    ref = (raw_ref or "").strip()
    if not ref or not _SAFE_IMAGE_REF_RE.fullmatch(ref):
        return None
    m = _IMAGE_REF_RE.fullmatch(ref)
    if not m:
        return None
    return {
        "raw": ref,
        "repo": m.group("repo"),
        "tag": m.group("tag") or "",
        "digest": m.group("digest") or "",
    }


def _repo_matches_digest(repo_digests: list[str], repo: str, digest: str) -> bool:
    if not digest:
        return False
    expected = f"{repo}@{digest}".lower()
    for rd in repo_digests:
        val = str(rd or "").strip().lower()
        if val == expected or val.endswith(f"@{digest.lower()}"):
            return True
    return False


def evaluate_service_candidate(
    *,
    service: str,
    env_var: str | None,
    current_image: str,
    target_ref: str,
    current_repo_digests: list[str],
    policy_entry: dict[str, Any],
) -> dict[str, Any]:
    """Validate and classify one service update strictly (fail-closed)."""
    blockers: list[str] = []
    risks: list[str] = []
    pol_mode = str(policy_entry.get("policy") or "notify_only")
    pol_reason = str(policy_entry.get("reason") or "").strip()

    if pol_mode == "local_build":
        blockers.append(f"{service}: policy 'local_build' cannot be updated via image digest (rebuild locally).")
    elif pol_mode == "tools_stopped":
        blockers.append(f"{service}: policy 'tools_stopped' is excluded from stack updates.")

    if not env_var or not _SAFE_ENV_VAR_RE.fullmatch(env_var):
        blockers.append(f"{service}: docker-compose.yml image must use an explicit ${{VAR:-default}} env variable for safe updates.")

    cur_p = parse_image_ref(current_image)
    if cur_p is None:
        blockers.append(f"{service}: current image reference is unparseable or missing.")

    tgt_p = parse_image_ref(target_ref) if target_ref else None
    if not target_ref:
        blockers.append(f"{service}: no explicit target image candidate provided.")
    elif tgt_p is None:
        blockers.append(f"{service}: invalid target image reference (use pinned repo[:tag]@sha256:<64hex>).")
    else:
        if not tgt_p["digest"]:
            blockers.append(f"{service}: target image lacks immutable @sha256:<64hex> digest (blind tags refused).")
        if tgt_p["tag"]:
            low_tag = tgt_p["tag"].lower()
            if low_tag in cur.UNPINNED_TAGS or cur.parse_stable_tag(tgt_p["tag"]) is None:
                blockers.append(f"{service}: target tag '{tgt_p['tag']}' is floating, pre-release, or invalid (never use latest).")

    upgrade_kind = "invalid"
    risk_level = "high"
    migration_risk = False
    action = "blocked"

    if cur_p is not None and tgt_p is not None and not blockers:
        if tgt_p["repo"] != cur_p["repo"]:
            blockers.append(
                f"{service}: target repository '{tgt_p['repo']}' does not match current repository '{cur_p['repo']}'."
            )
        else:
            same_digest = _repo_matches_digest(current_repo_digests, cur_p["repo"], tgt_p["digest"]) or (
                bool(cur_p["digest"]) and cur_p["digest"].lower() == tgt_p["digest"].lower()
            )
            if cur_p["tag"] and tgt_p["tag"]:
                kind = cur.classify_tag_upgrade(cur_p["tag"], tgt_p["tag"])
                if kind == "invalid":
                    blockers.append(f"{service}: cannot safely compare tags '{cur_p['tag']}' -> '{tgt_p['tag']}'.")
                elif kind == "downgrade":
                    blockers.append(f"{service}: downgrade '{cur_p['tag']}' -> '{tgt_p['tag']}' refused.")
                elif kind == "same":
                    if same_digest:
                        upgrade_kind = "up_to_date"
                        risk_level = "low"
                        action = "noop"
                    else:
                        upgrade_kind = "digest_change"
                        risk_level = "medium"
                        action = "update"
                        risks.append(f"{service}: same tag '{tgt_p['tag']}' with a different digest — verify upstream rebuild notes.")
                elif kind == "major":
                    upgrade_kind = "major"
                    risk_level = "high"
                    migration_risk = True
                    action = "update"
                    risks.append(f"{service}: MAJOR version upgrade ({cur_p['tag']} -> {tgt_p['tag']}) — high DB/breaking-change risk (requires --allow-major).")
                elif kind == "minor":
                    upgrade_kind = "minor"
                    risk_level = "medium"
                    migration_risk = service in STATEFUL_MIGRATION_SERVICES or bool(pol_reason)
                    action = "update"
                    risks.append(f"{service}: minor upgrade ({cur_p['tag']} -> {tgt_p['tag']}) — review release notes before applying.")
                else:
                    upgrade_kind = kind
                    risk_level = "medium" if pol_reason else "low"
                    migration_risk = service in STATEFUL_MIGRATION_SERVICES and bool(pol_reason)
                    action = "update"
            else:
                # Digest-only or tag->digest transition
                if same_digest:
                    upgrade_kind = "up_to_date"
                    risk_level = "low"
                    action = "noop"
                else:
                    upgrade_kind = "digest_change"
                    risk_level = "medium"
                    migration_risk = service in STATEFUL_MIGRATION_SERVICES
                    action = "update"
                    risks.append(f"{service}: digest change without matching semver pair — verify release notes manually.")

    if pol_reason and action == "update":
        risks.append(f"{service}: {pol_reason}")
    if migration_risk and action == "update":
        risks.append(f"{service}: stateful DB/config service — verified backup required; do not blind-restore SQLite after migration.")

    return {
        "service": service,
        "env_var": env_var or "",
        "policy": pol_mode,
        "current_image": cur_p["raw"] if cur_p else current_image,
        "current_repo": cur_p["repo"] if cur_p else "",
        "current_tag": cur_p["tag"] if cur_p else "",
        "current_digest": cur_p["digest"] if cur_p else "",
        "current_repo_digests": list(current_repo_digests),
        "target_image": tgt_p["raw"] if tgt_p else target_ref,
        "target_repo": tgt_p["repo"] if tgt_p else "",
        "target_tag": tgt_p["tag"] if tgt_p else "",
        "target_digest": tgt_p["digest"] if tgt_p else "",
        "upgrade_kind": upgrade_kind,
        "risk_level": risk_level,
        "migration_risk": migration_risk,
        "action": "blocked" if blockers else action,
        "blockers": blockers,
        "risks": risks,
    }


def _load_targets(
    *,
    services: list[str],
    target_args: list[str],
    targets_file: Path | None,
    diun_pending: Path | None,
    compose_text: str,
    env_map: dict[str, str],
) -> tuple[dict[str, str], list[str], list[str]]:
    targets: dict[str, str] = {}
    blockers: list[str] = []
    warnings: list[str] = []

    if targets_file is not None:
        if targets_file.is_symlink() or not targets_file.is_file():
            blockers.append(f"Targets file missing or symlink (refused): {targets_file}")
        else:
            try:
                loaded = json.loads(targets_file.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    blockers.append(f"Targets file must be a JSON object mapping service -> pinned image ref: {targets_file}")
                else:
                    for k, v in loaded.items():
                        ks = str(k).strip()
                        if not _SAFE_SVC_RE.fullmatch(ks):
                            blockers.append(f"Invalid service name in targets file: {ks!r}")
                            continue
                        targets[ks] = str(v).strip()
            except (OSError, json.JSONDecodeError) as exc:
                blockers.append(f"Failed reading targets file ({sanitize_text(type(exc).__name__)}): {targets_file}")

    for raw in target_args:
        if "=" not in raw:
            blockers.append(f"Invalid --target specification (expected service=image@sha256:...): {sanitize_text(raw)[:80]}")
            continue
        svc, ref = raw.split("=", 1)
        svc_s = svc.strip()
        if not _SAFE_SVC_RE.fullmatch(svc_s):
            blockers.append(f"Invalid service name in --target: {svc_s!r}")
            continue
        targets[svc_s] = ref.strip()

    if diun_pending is not None:
        if diun_pending.is_symlink() or not diun_pending.is_file():
            blockers.append(f"Diun pending file missing or symlink (refused): {diun_pending}")
        else:
            entries, bad_lines = cur.collect_diun_pending(diun_pending)
            if bad_lines:
                warnings.append(f"Ignored {bad_lines} malformed line(s) in Diun pending file.")
            for svc in services:
                if svc in targets:
                    continue
                _, cur_img = extract_compose_image_spec(compose_text, svc, env_map)
                cur_p = parse_image_ref(cur_img or "")
                if not cur_p:
                    continue
                matches = []
                for ent in entries:
                    ent_p = parse_image_ref(str(ent.get("image") or ""))
                    dig = str(ent.get("digest") or "").strip()
                    if ent_p and ent_p["repo"] == cur_p["repo"]:
                        if ent_p["digest"]:
                            matches.append(ent_p["raw"])
                        elif dig and re.fullmatch(r"sha256:[0-9a-f]{64}", dig):
                            matches.append(f"{ent_p['raw']}@{dig}")
                if len(matches) == 1:
                    targets[svc] = matches[0]
                elif len(matches) > 1:
                    blockers.append(f"{svc}: multiple Diun candidates found — specify --target {svc}=<repo[:tag]@sha256:...> explicitly.")

    return targets, blockers, warnings


def _parse_int_port(raw: str, default_port: int) -> int:
    try:
        v = int(str(raw).strip())
        if 1 <= v <= 65535:
            return v
    except (TypeError, ValueError):
        pass
    return default_port


def _is_loopback_bind(env_map: dict[str, str]) -> tuple[bool, str]:
    bind_raw = (env_map.get("BIND_ADDRESS") or "127.0.0.1").strip()
    if bind_raw in ("127.0.0.1", "::1", "localhost"):
        probe_host = f"[{bind_raw}]" if ":" in bind_raw else "127.0.0.1"
        return True, probe_host
    return False, bind_raw


def _classify_safe_probe_error(status: int | None, err: str | None) -> str:
    """Map HTTP/network errors to fixed non-sensitive reason tokens (never echoes URLs or keys)."""
    if err is not None:
        low = str(err).lower()
        if "timeout" in low or "timed out" in low:
            return "timeout"
        if "redirect" in low:
            return "redirect_blocked"
        if "refused" in low or "reset" in low or "unreachable" in low or "connect" in low:
            return "connection_error"
        return "request_failed"
    if isinstance(status, int) and 100 <= status <= 599:
        return f"HTTP {status}"
    return "request_failed"


def check_active_streams_and_imports(
    env_map: dict[str, str],
    running_services: set[str],
    *,
    http_client: HttpClient | None = None,
    timeout: float = 5.0,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fail-closed checks for active playback streams and download/import queues."""
    results: list[dict[str, Any]] = []
    blockers: list[str] = []
    is_lb, probe_host = _is_loopback_bind(env_map)
    client = http_client or HttpClient(user_agent="mediaserver-update-stack/1.0")

    def _get_json_strict(url: str, headers: dict[str, str] | None = None) -> tuple[Any | None, str]:
        if hasattr(client, "request_raw"):
            st, _ctype, body, err = client.request_raw(
                "GET",
                url,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
                disable_proxy=True,
            )
            if err is not None or st != 200:
                return None, _classify_safe_probe_error(st, err)
            try:
                return json.loads(body), ""
            except json.JSONDecodeError:
                return None, "invalid_json"
        st, obj, err = client.request("GET", url, headers=headers, timeout=timeout, max_retries=0)
        if err is not None or st != 200:
            return None, _classify_safe_probe_error(st, err)
        return obj, ""

    # Jellyfin active streams
    if "jellyfin" in running_services:
        jf_key = env_map.get("JELLYFIN_API_KEY", "").strip()
        if not is_lb:
            results.append({"service": "jellyfin", "check": "streams", "status": "fail", "detail": "non-loopback BIND_ADDRESS"})
            blockers.append("jellyfin: cannot verify active streams automatically on non-loopback BIND_ADDRESS.")
        elif not jf_key:
            results.append({"service": "jellyfin", "check": "streams", "status": "fail", "detail": "JELLYFIN_API_KEY missing"})
            blockers.append("jellyfin: JELLYFIN_API_KEY missing in .env — cannot verify 0 active playback streams (fail-closed).")
        else:
            port = _parse_int_port(env_map.get("JELLYFIN_PORT", "8096"), 8096)
            data, err = _get_json_strict(
                f"http://{probe_host}:{port}/Sessions",
                headers={"Authorization": f'MediaBrowser Token="{jf_key}"', "X-Emby-Token": jf_key},
            )
            if err:
                results.append({"service": "jellyfin", "check": "streams", "status": "fail", "detail": err})
                blockers.append(f"jellyfin: active stream check failed ({err}) — fail-closed.")
            else:
                try:
                    active = count_active_streams(data)
                except ValueError as exc:
                    results.append({"service": "jellyfin", "check": "streams", "status": "fail", "detail": str(exc)})
                    blockers.append("jellyfin: unexpected /Sessions response payload — fail-closed.")
                else:
                    if active > 0:
                        results.append({"service": "jellyfin", "check": "streams", "status": "fail", "detail": f"{active} active stream(s)"})
                        blockers.append(f"jellyfin: {active} active playback stream(s) — wait until idle before updating.")
                    else:
                        results.append({"service": "jellyfin", "check": "streams", "status": "ok", "detail": "0 active streams"})

    # Radarr / Sonarr active downloads or imports
    for svc, key_name in (("radarr", "RADARR_API_KEY"), ("sonarr", "SONARR_API_KEY")):
        if svc not in running_services:
            continue
        api_key = env_map.get(key_name, "").strip()
        port_key, def_port = _DOWNLOAD_CLIENT_PORTS[svc]
        if not is_lb:
            results.append({"service": svc, "check": "queue", "status": "fail", "detail": "non-loopback BIND_ADDRESS"})
            blockers.append(f"{svc}: cannot verify active download/import queue on non-loopback BIND_ADDRESS.")
            continue
        if not api_key:
            results.append({"service": svc, "check": "queue", "status": "fail", "detail": f"{key_name} missing"})
            blockers.append(f"{svc}: {key_name} missing in .env — cannot verify idle download/import queue (fail-closed).")
            continue
        port = _parse_int_port(env_map.get(port_key, str(def_port)), def_port)
        data, err = _get_json_strict(
            f"http://{probe_host}:{port}/api/v3/queue?pageSize=20",
            headers={"X-Api-Key": api_key},
        )
        if err or not isinstance(data, dict):
            detail = err or "invalid queue object"
            results.append({"service": svc, "check": "queue", "status": "fail", "detail": detail})
            blockers.append(f"{svc}: queue/import check failed ({detail}) — fail-closed.")
            continue
        total = data.get("totalRecords")
        if not isinstance(total, int) or isinstance(total, bool) or total < 0:
            results.append({"service": svc, "check": "queue", "status": "fail", "detail": "invalid totalRecords"})
            blockers.append(f"{svc}: invalid queue totalRecords — fail-closed.")
        elif total > 0:
            results.append({"service": svc, "check": "queue", "status": "fail", "detail": f"{total} queued/importing item(s)"})
            blockers.append(f"{svc}: {total} active download/import item(s) in queue — wait until idle before updating.")
        else:
            results.append({"service": svc, "check": "queue", "status": "ok", "detail": "0 queued/importing items"})

    # SABnzbd active downloads / post-processing
    if "sabnzbd" in running_services:
        sab_key = env_map.get("SABNZBD_API_KEY", "").strip()
        port_key, def_port = _DOWNLOAD_CLIENT_PORTS["sabnzbd"]
        if not is_lb:
            results.append({"service": "sabnzbd", "check": "queue", "status": "fail", "detail": "non-loopback BIND_ADDRESS"})
            blockers.append("sabnzbd: cannot verify active downloads on non-loopback BIND_ADDRESS.")
        elif not sab_key:
            results.append({"service": "sabnzbd", "check": "queue", "status": "fail", "detail": "SABNZBD_API_KEY missing"})
            blockers.append("sabnzbd: SABNZBD_API_KEY missing in .env — cannot verify idle download queue (fail-closed).")
        else:
            port = _parse_int_port(env_map.get(port_key, str(def_port)), def_port)
            data, err = _get_json_strict(
                f"http://{probe_host}:{port}/api?mode=queue&output=json&apikey={sab_key}",
            )
            if err or not isinstance(data, dict) or not isinstance(data.get("queue"), dict):
                detail = err or "invalid queue object"
                results.append({"service": "sabnzbd", "check": "queue", "status": "fail", "detail": detail})
                blockers.append(f"sabnzbd: queue check failed ({detail}) — fail-closed.")
            else:
                qobj = data["queue"]
                q_status = str(qobj.get("status") or "").strip().lower()
                slots = qobj.get("slots")
                raw_cnt = qobj.get("noofslots", len(slots) if isinstance(slots, list) else -1)
                cnt = int(raw_cnt) if str(raw_cnt).isdigit() else -1
                if cnt < 0:
                    results.append({"service": "sabnzbd", "check": "queue", "status": "fail", "detail": "invalid noofslots"})
                    blockers.append("sabnzbd: invalid queue count — fail-closed.")
                elif cnt > 0:
                    results.append({"service": "sabnzbd", "check": "queue", "status": "fail", "detail": f"{cnt} active/queued download(s)"})
                    blockers.append(f"sabnzbd: {cnt} active/queued download(s) — wait until idle before updating.")
                elif q_status and q_status not in ("idle", "paused"):
                    results.append({"service": "sabnzbd", "check": "queue", "status": "fail", "detail": f"queue status={q_status}"})
                    blockers.append(f"sabnzbd: queue status is '{q_status}' (expected idle/paused) — wait until idle before updating.")
                else:
                    h_data, h_err = _get_json_strict(
                        f"http://{probe_host}:{port}/api?mode=history&limit=10&output=json&apikey={sab_key}",
                    )
                    if h_err:
                        results.append({"service": "sabnzbd", "check": "postproc", "status": "fail", "detail": h_err})
                        blockers.append(f"sabnzbd: history/post-processing check failed ({h_err}) — fail-closed.")
                    else:
                        try:
                            active_pp = count_sab_active_postproc(h_data)
                        except ValueError:
                            results.append({"service": "sabnzbd", "check": "postproc", "status": "fail", "detail": "invalid history payload"})
                            blockers.append("sabnzbd: unexpected history payload — fail-closed.")
                        else:
                            if active_pp > 0:
                                results.append({"service": "sabnzbd", "check": "postproc", "status": "fail", "detail": f"{active_pp} active post-processing job(s)"})
                                blockers.append(f"sabnzbd: {active_pp} active post-processing job(s) (unpack/repair/verify/move) — wait until idle before updating.")
                            else:
                                results.append({"service": "sabnzbd", "check": "queue", "status": "ok", "detail": "0 active downloads/post-processing"})

    return results, blockers


def _inspect_container(container_id: str, *, runner: Any) -> dict[str, Any] | None:
    if not container_id:
        return None
    try:
        cp = runner(["docker", "inspect", container_id], text=True, capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if cp.returncode != 0:
        return None
    try:
        arr = json.loads(cp.stdout)
        if isinstance(arr, list) and arr and isinstance(arr[0], dict):
            return arr[0]
    except json.JSONDecodeError:
        pass
    return None


def _inspect_image(image_ref: str, *, runner: Any) -> dict[str, Any] | None:
    if not image_ref:
        return None
    try:
        cp = runner(["docker", "image", "inspect", image_ref], text=True, capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if cp.returncode != 0:
        return None
    try:
        arr = json.loads(cp.stdout)
        if isinstance(arr, list) and arr and isinstance(arr[0], dict):
            return arr[0]
    except json.JSONDecodeError:
        pass
    return None


def _platform_string(img_obj: dict[str, Any] | None) -> str:
    if not isinstance(img_obj, dict):
        return ""
    os_name = str(img_obj.get("Os") or "").strip().lower()
    arch = str(img_obj.get("Architecture") or "").strip().lower()
    if os_name and arch:
        return f"{os_name}/{arch}"
    return ""


def _resolve_backup_dir(env_map: dict[str, str], repo_root: Path, override: Path | None) -> Path:
    if override is not None:
        return override
    raw = (env_map.get("BACKUP_DIR") or "./runtime/backups").strip() or "./runtime/backups"
    p = Path(raw)
    return p if p.is_absolute() else (repo_root / p)


def _resolve_data_media_config(env_map: dict[str, str], repo_root: Path) -> tuple[Path, Path, Path]:
    def _res(key: str, default: str) -> Path:
        raw = (env_map.get(key) or default).strip() or default
        p = Path(raw)
        return p if p.is_absolute() else (repo_root / p)

    return (
        _res("CONFIG_DIR", "./runtime/config"),
        _res("DATA_ROOT", "./runtime/data"),
        _res("MEDIA_DIR", "./runtime/media"),
    )


def verify_backup_archive(archive_path: Path, *, min_sqlite_dbs: int = 0) -> tuple[bool, str, int, str]:
    """Verify gzip/tar integrity, docker-compose.yml presence, and SQLite snapshots."""
    sha, err = _sha256_file_nofollow(archive_path)
    if err:
        return False, "", 0, err
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            members = tf.getmembers()
        names = {m.name for m in members if m.isfile()}
        if "docker-compose.yml" not in names:
            return False, "", 0, "docker-compose.yml missing inside backup archive"
        snaps = [
            m
            for m in members
            if m.isfile()
            and m.name.startswith("sqlite_snapshots/")
            and m.name.endswith((".db", ".sqlite", ".sqlite3"))
            and m.size > 0
        ]
        if len(snaps) < min_sqlite_dbs:
            return False, "", len(snaps), f"expected >= {min_sqlite_dbs} SQLite snapshot(s), found {len(snaps)}"
        return True, sha, len(snaps), ""
    except (OSError, tarfile.TarError, EOFError) as exc:
        return False, "", 0, f"backup archive corrupt ({sanitize_text(type(exc).__name__)})"


def update_env_image_key(env_path: Path, env_var: str, target_ref: str) -> None:
    """Atomically replace (or append) a single IMAGE env variable while preserving 0600 & secrets."""
    if env_path.is_symlink() or not env_path.is_file():
        raise ValueError(f"Refusing to modify missing or symlink .env: {env_path}")
    if not _SAFE_ENV_VAR_RE.fullmatch(env_var):
        raise ValueError(f"Unsafe env variable name refused: {env_var!r}")
    if not _SAFE_IMAGE_REF_RE.fullmatch(target_ref):
        raise ValueError("Unsafe characters in target image reference refused.")

    orig_text = env_path.read_text(encoding="utf-8")
    lines = orig_text.splitlines(keepends=True)
    key_re = re.compile(rf"^\s*(?:export\s+)?{re.escape(env_var)}\s*=")
    replaced = False
    new_lines: list[str] = []
    for line in lines:
        if not replaced and key_re.match(line):
            eol = "\r\n" if line.endswith("\r\n") else "\n"
            new_lines.append(f"{env_var}={target_ref}{eol}")
            replaced = True
        else:
            new_lines.append(line)
    if not replaced:
        if new_lines and not new_lines[-1].endswith(("\n", "\r\n")):
            new_lines[-1] += "\n"
        new_lines.append(f"{env_var}={target_ref}\n")
    ic._atomic_write_private(env_path, "".join(new_lines))


def _preferred_rollback_ref(svc_plan: dict[str, Any]) -> str:
    cur_repo = str(svc_plan.get("current_repo") or "")
    cur_dig = str(svc_plan.get("current_digest") or "")
    cur_tag = str(svc_plan.get("current_tag") or "")
    if cur_dig and cur_repo:
        return f"{cur_repo}:{cur_tag}@{cur_dig}" if cur_tag else f"{cur_repo}@{cur_dig}"
    for rd in svc_plan.get("current_repo_digests") or []:
        rd_s = str(rd or "").strip()
        if cur_repo and rd_s.startswith(f"{cur_repo}@sha256:"):
            dig = rd_s.split("@", 1)[1]
            return f"{cur_repo}:{cur_tag}@{dig}" if cur_tag else rd_s
    return str(svc_plan.get("current_image") or "")


def format_rollback_steps(
    svc_plan: dict[str, Any],
    *,
    prefix_cmd: list[str],
    backup_archive: str,
    backup_sha256: str,
    env_backup_path: str,
    prev_image_exists: bool | None,
    lang: str,
) -> list[str]:
    svc = svc_plan["service"]
    env_var = svc_plan["env_var"]
    rb_ref = _preferred_rollback_ref(svc_plan)
    prev_id = svc_plan.get("previous_image_id") or "unknown"
    cmd_str = " ".join([*prefix_cmd, "up", "-d", "--no-deps", "--pull", "never", svc])
    logs_str = " ".join([*prefix_cmd, "logs", "--tail", "80", svc])
    db_warn = _TEXT[lang]["db_warning"]
    if lang == "de":
        steps = [
            f"1. Logs zuerst prüfen: {logs_str}",
            f"2. Vorheriges lokales Image vorhanden: {prev_image_exists if prev_image_exists is not None else 'unbekannt'} (ID: {prev_id})",
            f"3. Optional (nach Prüfung von DB-Migrationen!) in .env setzen: {env_var}={rb_ref}"
            + (f"  (0600-.env-Sicherung: {env_backup_path})" if env_backup_path else ""),
            f"4. Nur diesen Dienst ohne Abhängigkeiten neu erstellen: {cmd_str}",
            "5. Zustand prüfen: python3 scripts/install.py --doctor --lang de",
            f"6. {db_warn}",
        ]
        if backup_archive:
            steps.append(f"   Verifiziertes Config-Backup: {backup_archive} (sha256={backup_sha256})")
        return steps
    steps = [
        f"1. Inspect logs first: {logs_str}",
        f"2. Previous local image present: {prev_image_exists if prev_image_exists is not None else 'unknown'} (ID: {prev_id})",
        f"3. After checking DB migrations, restore in .env: {env_var}={rb_ref}"
        + (f"  (0600 .env backup: {env_backup_path})" if env_backup_path else ""),
        f"4. Recreate ONLY this service without touching siblings: {cmd_str}",
        "5. Verify stack health: python3 scripts/install.py --doctor --lang en",
        f"6. {db_warn}",
    ]
    if backup_archive:
        steps.append(f"   Verified config backup: {backup_archive} (sha256={backup_sha256})")
    return steps


def _classify_blocker_code(msg: str) -> str:
    """Map canonical English blocker text to a stable machine-readable code."""
    low = (msg or "").lower()
    if "--apply requires --confirm-plan" in low:
        return "missing_confirm_plan"
    if "missing or invalid --confirm-plan" in low:
        return "invalid_confirm_plan"
    if "non-interactive --apply requires --yes" in low:
        return "missing_yes_flag"
    if "lock file is a symlink" in low:
        return "lock_symlink"
    if "currently holds lock" in low:
        return "lock_busy"
    if "plan drift detected" in low:
        return "plan_drift"
    if "major upgrade included in plan" in low:
        return "major_upgrade_requires_flag"
    if "previous controlled update ended" in low:
        return "previous_update_failed"
    if "incomplete installer state" in low:
        return "incomplete_install_recovery"
    if "active playback stream" in low:
        return "active_streams"
    if "active download/import item" in low or "active/queued download" in low or "queue status is" in low:
        return "active_queue"
    if "active post-processing job" in low:
        return "active_postproc"
    if "missing in .env" in low:
        return "missing_api_key"
    if "non-loopback bind_address" in low:
        return "non_loopback_bind"
    if "check failed" in low or "invalid queue" in low or "unexpected" in low:
        return "api_check_failed"
    if "container is not present" in low:
        return "container_missing"
    if "container state is" in low:
        return "container_not_running"
    if "container health is" in low:
        return "container_unhealthy"
    if "policy 'local_build'" in low or "policy 'tools_stopped'" in low:
        return "service_policy_excluded"
    if "lacks immutable @sha256" in low:
        return "missing_digest"
    if "no explicit target" in low or "invalid target" in low or "invalid --target" in low:
        return "invalid_target"
    if "floating, pre-release, or invalid" in low:
        return "floating_tag"
    if "downgrade '" in low:
        return "downgrade_refused"
    if "does not match current repository" in low:
        return "repo_mismatch"
    if "symlink" in low:
        return "symlink_refused"
    if low.startswith("preflight:") or "blocked by preflight" in low:
        return "preflight_blocked"
    if "low free space" in low:
        return "backup_space_low"
    if "docker cli" in low:
        return "docker_unavailable"
    return "generic_blocker"


def _blocker_fields(blockers: list[str]) -> dict[str, list[str]]:
    clean = list(dict.fromkeys(str(b) for b in blockers if str(b).strip()))
    codes = list(dict.fromkeys(_classify_blocker_code(b) for b in clean))
    return {"blockers": clean, "blocker_codes": codes}


def _loc_msg(msg: str, lang: str) -> str:
    """Translate presentation-layer text via central i18n while keeping raw nested details intact."""
    if lang != "de" or not msg:
        return msg
    # Unwrap known structured prefixes first so nested canonical details localize too
    # (third-party raw stderr in docker pull/up messages stays verbatim via regex patterns).
    for prefix, de_prefix in (
        ("post-update verification failed for ", "Prüfung nach Update fehlgeschlagen für "),
        ("Mandatory pre-update backup failed (zero changes applied): ", "Verpflichtendes Backup vor dem Update fehlgeschlagen (keine Änderungen vorgenommen): "),
        ("preflight: ", "Preflight: "),
    ):
        if msg.startswith(prefix):
            rest = msg[len(prefix):]
            if prefix.endswith("for ") and ": " in rest:
                svc, detail = rest.split(": ", 1)
                return f"{de_prefix}{svc}: {localize_message(detail, lang)}"
            return f"{de_prefix}{localize_message(rest, lang)}"
    return localize_message(msg, lang)


def compute_update_plan_sha256(plan: dict[str, Any]) -> str:
    """Deterministic SHA-256 over canonical non-secret update plan fields."""
    canonical = {
        "schema_version": plan.get("schema_version"),
        "project_dir_name": plan.get("project_dir_name"),
        "compose_sha256": plan.get("compose_sha256"),
        "overlay_sha256s": plan.get("overlay_sha256s"),
        "env_sha256": plan.get("env_sha256"),
        "state_sha256": plan.get("state_sha256"),
        "profiles": plan.get("profiles"),
        "overlays": plan.get("overlays"),
        "services": [
            {
                "service": s["service"],
                "env_var": s["env_var"],
                "action": s["action"],
                "current_image": s["current_image"],
                "previous_container_id": s["previous_container_id"],
                "previous_image_id": s["previous_image_id"],
                "target_image": s["target_image"],
                "target_digest": s["target_digest"],
                "upgrade_kind": s["upgrade_kind"],
                "migration_risk": s["migration_risk"],
                "current_platform": s["current_platform"],
            }
            for s in plan.get("services", [])
        ],
    }
    return ic._sha256_text(json.dumps(canonical, sort_keys=True, separators=(",", ":")))


def build_update_plan(
    *,
    repo_root: Path = ic.REPO_ROOT,
    env_output: Path | None = None,
    state_output: Path | None = None,
    compose_file: Path | None = None,
    policy_path: Path | None = None,
    backup_dir_override: Path | None = None,
    services: list[str],
    target_args: list[str] | None = None,
    targets_file: Path | None = None,
    diun_pending: Path | None = None,
    min_backup_free_mib: int = 512,
    ack_previous_failure: bool = False,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    http_client: HttpClient | None = None,
    preflight_fn: Any = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Build a strictly read-only update plan (zero file writes, zero pulls, zero restarts)."""
    repo_root = repo_root.resolve()
    env_path = env_output if env_output is not None else (repo_root / ".env")
    state_path = state_output if state_output is not None else (repo_root / "runtime" / "installer-state.json")
    comp_path = compose_file if compose_file is not None else (repo_root / "docker-compose.yml")
    pol_path = policy_path if policy_path is not None else (repo_root / "host" / "maintenance" / "container-policy.example.json")

    blockers: list[str] = []
    warnings: list[str] = []
    risks: list[str] = []
    active_checks: list[dict[str, Any]] = []
    service_plans: list[dict[str, Any]] = []

    req_services: list[str] = []
    for raw_s in services:
        s = raw_s.strip()
        if not s:
            continue
        if not _SAFE_SVC_RE.fullmatch(s):
            blockers.append(f"Invalid service name: {s!r}")
            continue
        if s not in req_services:
            req_services.append(s)
    if not req_services:
        blockers.append("No services specified. Pass --services <svc1,svc2> explicitly.")

    # 1. Symlink / recovery / journal guards (fail-closed)
    env_sha, env_err = _sha256_file_nofollow(env_path)
    if env_err:
        blockers.append(f".env check failed ({env_err}).")
    comp_sha, comp_err = _sha256_file_nofollow(comp_path)
    if comp_err:
        blockers.append(f"docker-compose.yml check failed ({comp_err}).")

    state_sha = ""
    if state_path.is_symlink():
        blockers.append(f"Installer state file is a symlink (refused): {state_path}")
    elif state_path.exists():
        state_sha, st_err = _sha256_file_nofollow(state_path)
        if st_err:
            blockers.append(f"Installer state check failed ({st_err}).")

    rec_info = ic.read_recovery_state(state_path)
    if rec_info["symlink"] or rec_info["corrupt"]:
        blockers.append(rec_info["error"])
    elif rec_info["data"] and rec_info["data"].get("install_in_progress"):
        phase = str(rec_info["data"].get("phase") or "unknown")
        blockers.append(f"Incomplete installer state (install_in_progress=true, phase={phase}) — resolve with `install.py --resume` or `--doctor` first.")

    uj_info = read_update_journal(state_path)
    if uj_info["symlink"] or uj_info["corrupt"]:
        blockers.append(uj_info["error"])
    elif uj_info["data"] and str(uj_info["data"].get("status") or "") in ("in_progress", "failed"):
        msg = (
            f"Previous controlled update ended with status={uj_info['data'].get('status')} "
            f"(failed_service={uj_info['data'].get('failed_service') or 'unknown'}). Inspect {uj_info['path']} first."
        )
        if ack_previous_failure:
            warnings.append(msg + " (acknowledged via --ack-previous-failure)")
        else:
            blockers.append(msg + " Pass --ack-previous-failure only after manual review.")

    env_map = ic._parse_env_file_map(env_path) if (env_path.is_file() and not env_path.is_symlink()) else {}
    compose_text = comp_path.read_text(encoding="utf-8") if (comp_path.is_file() and not comp_path.is_symlink()) else ""

    policy: dict[str, Any] = {}
    if pol_path.is_symlink():
        blockers.append(f"Policy file is a symlink (refused): {pol_path}")
    elif pol_path.is_file():
        try:
            loaded_pol = json.loads(pol_path.read_text(encoding="utf-8"))
            if isinstance(loaded_pol, dict):
                policy = loaded_pol
        except (OSError, json.JSONDecodeError) as exc:
            blockers.append(f"Policy file unreadable ({sanitize_text(type(exc).__name__)}): {pol_path}")

    # Load installer schema/state if present so selected profiles/overlays match exactly
    profiles: list[str] = []
    overlays: list[str] = []
    overlay_files: list[str] = []
    if state_path.is_file() and not state_path.is_symlink() and (repo_root / "scripts/toolkit/installer_schema.json").is_file():
        try:
            schema = ic.load_schema()
            cfg = ic.load_config_file(state_path, schema)
            env_ex = repo_root / ".env.example"
            inst_plan = ic.build_plan(cfg, schema, env_example=env_ex, env_output=env_path, state_output=state_path, dry_run=True)
            profiles = list(inst_plan.get("profiles") or [])
            overlays = list(inst_plan.get("overlays") or [])
            overlay_files = list(inst_plan.get("overlay_files") or [])
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            blockers.append(f"Installer state invalid ({sanitize_text(type(exc).__name__)}): {state_path}")

    overlay_sha256s: dict[str, str] = {}
    prefix_cmd = ["docker", "compose", "--env-file", str(env_path), "-f", str(comp_path)]
    for ov_rel in overlay_files:
        ov_p = repo_root / ov_rel
        oh, oerr = _sha256_file_nofollow(ov_p)
        if oerr:
            blockers.append(f"Overlay file check failed ({oerr}).")
        else:
            overlay_sha256s[ov_rel] = oh
        prefix_cmd.extend(["-f", str(ov_p)])
    for prof in profiles:
        prefix_cmd.extend(["--profile", prof])

    # 2. Backup directory check & free disk headroom
    backup_dir = _resolve_backup_dir(env_map, repo_root, backup_dir_override)
    if backup_dir.is_symlink():
        blockers.append(f"Backup directory is a symlink (refused): {backup_dir}")
    else:
        probe_dir = backup_dir if backup_dir.exists() else backup_dir.parent
        free_b = cur.disk_free_bytes(str(probe_dir)) if probe_dir.exists() else None
        if free_b is None:
            blockers.append(f"Backup directory disk space unreadable: {backup_dir}")
        elif free_b < int(min_backup_free_mib) * 1024**2:
            blockers.append(f"Backup directory low free space: {free_b // (1024**2)} MiB (< {min_backup_free_mib} MiB).")
        if backup_dir.exists() and not backup_dir.is_dir():
            blockers.append(f"Backup path is not a directory: {backup_dir}")

    # 3. Reuse container_update_report.run_preflight() (mounts, RAM, /, /boot, busy procs)
    cfg_dir, data_dir, media_dir = _resolve_data_media_config(env_map, repo_root)
    pf_cfg = dict(policy)
    pf_paths = dict(pf_cfg.get("paths") or {})
    pf_paths.setdefault("canary_name", ".mount_ok")
    pf_paths["data_dir"] = str(data_dir)
    pf_paths["media_dir"] = str(media_dir)
    if "MOUNT_GUARD_CANARY_NAME" in env_map and env_map["MOUNT_GUARD_CANARY_NAME"].strip():
        pf_paths["canary_name"] = env_map["MOUNT_GUARD_CANARY_NAME"].strip()
    if "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE" in env_map:
        pf_paths["require_separate_device"] = env_map["MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE"].strip().lower() not in ("0", "false", "no", "off")
    pf_cfg["paths"] = pf_paths
    pf_sub = dict(pf_cfg.get("preflight") or {})
    # Stream check runs separately & fail-closed below when Jellyfin is running
    pf_sub["require_jellyfin_idle"] = False
    pf_cfg["preflight"] = pf_sub

    mg_enabled = env_map.get("MOUNT_GUARD_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
    if preflight_fn is not None:
        pf_res = preflight_fn(env_map, pf_cfg)
    else:
        pf_res = cur.run_preflight(
            env_map,
            pf_cfg,
            mount_check=(lambda: (True, [])) if not mg_enabled else None,
        )
    if not pf_res.ok:
        blockers.extend(f"preflight: {r}" for r in pf_res.reasons)

    # 4. Targets parsing
    targets, tgt_blockers, tgt_warnings = _load_targets(
        services=req_services,
        target_args=target_args or [],
        targets_file=targets_file,
        diun_pending=diun_pending,
        compose_text=compose_text,
        env_map=env_map,
    )
    blockers.extend(tgt_blockers)
    warnings.extend(tgt_warnings)

    # 5. Inspect Docker Compose project state & current containers (read-only)
    compose_rows: list[dict[str, Any]] = []
    container_id_map: dict[str, str] = {}
    running_services: set[str] = set()
    docker_ok = bool(which("docker"))
    if not docker_ok:
        blockers.append("Docker CLI ('docker') not found on PATH.")
    elif not env_err and not comp_err:
        try:
            cp_ps = runner([*prefix_cmd, "ps", "--all", "--format", "json"], text=True, capture_output=True, timeout=20, check=False)
            if cp_ps.returncode != 0:
                blockers.append(
                    f"docker compose ps failed (exit {cp_ps.returncode}): {sanitize_text((cp_ps.stderr or '').strip())[:180]}"
                )
            else:
                compose_rows = doctor.parse_compose_ps_json(cp_ps.stdout)
        except (OSError, subprocess.SubprocessError) as exc:
            blockers.append(f"docker compose ps error: {sanitize_text(type(exc).__name__)}")

    for row in compose_rows:
        svc_name = str(row.get("Service") or "").strip()
        cid = str(row.get("ID") or "").strip()
        state_s = str(row.get("State") or "").strip().lower()
        if svc_name:
            if cid:
                container_id_map[svc_name] = cid
            if state_s == "running":
                running_services.add(svc_name)

    # 6. Active streams & downloads/imports check (fail-closed for running media services)
    if running_services:
        active_checks, stream_blockers = check_active_streams_and_imports(
            env_map,
            running_services,
            http_client=http_client,
            timeout=timeout,
        )
        blockers.extend(stream_blockers)

    # 7. Evaluate every explicitly selected service
    pol_services = policy.get("services") if isinstance(policy.get("services"), dict) else {}
    host_arch = cur.resolve_registry_arch(str(policy.get("registry_arch") or "auto"))
    for svc in req_services:
        env_var, cur_img = extract_compose_image_spec(compose_text, svc, env_map)
        if not cur_img:
            blockers.append(f"{svc}: service not found or image unset in {comp_path.name}.")
            continue
        row = doctor._match_service_row(svc, compose_rows)
        if row is None:
            blockers.append(f"{svc}: container is not present in this Compose project (start/verify first).")
            continue
        c_state = str(row.get("State") or "unknown").strip().lower()
        c_health = str(row.get("Health") or "").strip().lower()
        cid = str(row.get("ID") or "").strip()
        if c_state != "running":
            blockers.append(f"{svc}: container state is '{c_state}' (must be running and healthy before updating).")
        elif c_health not in ("", "healthy"):
            blockers.append(f"{svc}: container health is '{c_health}' (must be healthy before updating).")

        insp = _inspect_container(cid, runner=runner) if (docker_ok and cid) else None
        if docker_ok and insp is None:
            blockers.append(f"{svc}: unable to inspect current container '{cid[:12]}' (unknown state).")
        prev_img_id = str((insp or {}).get("Image") or "")
        img_insp = _inspect_image(prev_img_id, runner=runner) if (docker_ok and prev_img_id) else None
        repo_digests = list((img_insp or {}).get("RepoDigests") or [])
        cur_plat = _platform_string(img_insp) or (f"linux/{host_arch}" if host_arch != "any" else "")
        has_hc = bool(((insp or {}).get("Config") or {}).get("Healthcheck"))

        ev = evaluate_service_candidate(
            service=svc,
            env_var=env_var,
            current_image=cur_img,
            target_ref=targets.get(svc, ""),
            current_repo_digests=repo_digests,
            policy_entry=pol_services.get(svc, {}) if isinstance(pol_services.get(svc), dict) else {},
        )
        ev["previous_container_id"] = cid
        ev["previous_image_id"] = prev_img_id
        ev["previous_state"] = c_state
        ev["previous_health"] = c_health
        ev["has_healthcheck"] = has_hc
        ev["current_platform"] = cur_plat
        blockers.extend(ev["blockers"])
        risks.extend(ev["risks"])
        service_plans.append(ev)

    # Deduplicate while preserving order
    blockers = list(dict.fromkeys(blockers))
    warnings = list(dict.fromkeys(warnings))
    risks = list(dict.fromkeys(risks))

    has_updates = any(s["action"] == "update" for s in service_plans)
    has_major = any(s["action"] == "update" and s["upgrade_kind"] == "major" for s in service_plans)
    plan: dict[str, Any] = {
        "schema_version": 1,
        "dry_run": True,
        "project_dir_name": repo_root.name,
        "compose_file": str(comp_path),
        "compose_sha256": comp_sha,
        "overlay_files": overlay_files,
        "overlay_sha256s": overlay_sha256s,
        "env_file": str(env_path),
        "env_sha256": env_sha,
        "state_file": str(state_path),
        "state_sha256": state_sha,
        "backup_dir": str(backup_dir),
        "config_dir": str(cfg_dir),
        "data_dir": str(data_dir),
        "media_dir": str(media_dir),
        "profiles": profiles,
        "overlays": overlays,
        "compose_prefix_cmd": prefix_cmd,
        "host_arch": host_arch,
        "pre_update_container_ids": container_id_map,
        "services": service_plans,
        "active_checks": active_checks,
        "has_updates": has_updates,
        "has_major": has_major,
        "blockers": blockers,
        "blocker_codes": list(dict.fromkeys(_classify_blocker_code(b) for b in blockers)),
        "warnings": warnings,
        "risks": risks,
        "ready_to_apply": len(blockers) == 0 and has_updates,
        "status": "blocked" if blockers else ("ready" if has_updates else "noop"),
    }
    plan["plan_sha256"] = compute_update_plan_sha256(plan)
    return plan


def _wait_service_healthy(
    *,
    prefix_cmd: list[str],
    service: str,
    expected_image_id: str,
    has_healthcheck: bool,
    env_map: dict[str, str],
    runner: Any,
    http_client: HttpClient | None,
    health_timeout: float,
    poll_interval: float = 1.0,
) -> tuple[bool, str, str]:
    """Wait until recreated container runs the exact new image, is healthy, and passes HTTP probe."""
    deadline = time.monotonic() + max(5.0, float(health_timeout))
    last_err = "timed out waiting for healthy container"
    new_cid = ""
    while time.monotonic() < deadline:
        try:
            cp_ps = runner([*prefix_cmd, "ps", "--all", "--format", "json"], text=True, capture_output=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            last_err = f"compose ps error ({sanitize_text(type(exc).__name__)})"
            time.sleep(poll_interval)
            continue
        if cp_ps.returncode != 0:
            last_err = f"compose ps failed (exit {cp_ps.returncode})"
            time.sleep(poll_interval)
            continue
        rows = doctor.parse_compose_ps_json(cp_ps.stdout)
        row = doctor._match_service_row(service, rows)
        if row is None:
            last_err = f"container '{service}' missing after recreate"
            time.sleep(poll_interval)
            continue
        new_cid = str(row.get("ID") or "").strip()
        c_state = str(row.get("State") or "").strip().lower()
        c_health = str(row.get("Health") or "").strip().lower()
        if c_state in ("exited", "dead", "restarting"):
            return False, new_cid, f"container entered state={c_state}"
        if c_state != "running":
            last_err = f"container state={c_state}"
            time.sleep(poll_interval)
            continue
        insp = _inspect_container(new_cid, runner=runner)
        if insp is None:
            last_err = "unable to inspect recreated container"
            time.sleep(poll_interval)
            continue
        actual_img_id = str(insp.get("Image") or "")
        if actual_img_id != expected_image_id:
            return False, new_cid, f"running image mismatch (expected {expected_image_id[:19]}, got {actual_img_id[:19]})"
        if has_healthcheck or c_health:
            if c_health == "unhealthy":
                return False, new_cid, "container reported health=unhealthy"
            if c_health != "healthy":
                last_err = f"container health={c_health or 'starting'}"
                time.sleep(poll_interval)
                continue
        # Strict local HTTP semantic probe for known Blueprint services on loopback
        if service in doctor.LOCAL_HTTP_PROBES:
            is_lb, probe_host = _is_loopback_bind(env_map)
            if is_lb:
                port_key, def_port, path, expect = doctor.LOCAL_HTTP_PROBES[service]
                port = _parse_int_port(env_map.get(port_key, str(def_port)), def_port)
                url = f"http://{probe_host}:{port}{path}"
                client = http_client or HttpClient(user_agent="mediaserver-update-stack/1.0")
                st, ctype, raw_body, err = client.request_raw("GET", url, timeout=5.0, allow_redirects=False, disable_proxy=True)
                ok_http, detail = doctor._evaluate_probe_response(st, ctype, raw_body, err, expect)
                if not ok_http:
                    last_err = f"HTTP probe failed ({detail})"
                    time.sleep(poll_interval)
                    continue
        return True, new_cid, "ok"
    return False, new_cid, last_err


def _run_verified_backup(
    plan: dict[str, Any],
    *,
    repo_root: Path,
    env_map: dict[str, str],
    backup_script: Path | None = None,
    min_sqlite_dbs: int = 0,
    runner: Any = subprocess.run,
) -> tuple[bool, str, str, int, str]:
    """Run scripts/backup_configs.sh (excluding .env, no pruning) and verify created archive."""
    script = backup_script if backup_script is not None else (repo_root / "scripts" / "backup_configs.sh")
    if script.is_symlink() or not script.is_file():
        return False, "", "", 0, f"backup script missing or symlink: {script}"
    backup_dir = Path(plan["backup_dir"])
    if backup_dir.is_symlink():
        return False, "", "", 0, f"backup directory is a symlink: {backup_dir}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)
    before = {p.name for p in backup_dir.glob("mediaserver_configs_*.tar.gz")}
    b_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "SOURCE_DIR": str(repo_root),
        "CONFIG_DIR": str(plan["config_dir"]),
        "BACKUP_DIR": str(backup_dir),
        "DATA_DIR": str(plan["data_dir"]),
        "MEDIA_DIR": str(plan["media_dir"]),
        "MIRROR_DIR": "",
        "BACKUP_INCLUDE_ENV": "false",
        "BACKUP_PRUNE_ENABLED": "false",
        "MIN_SQLITE_DBS": str(int(min_sqlite_dbs)),
    }
    if env_map.get("MOUNT_GUARD_CANARY_NAME"):
        b_env["MOUNT_GUARD_CANARY_NAME"] = env_map["MOUNT_GUARD_CANARY_NAME"]
    cp = runner(["bash", str(script)], env=b_env, text=True, capture_output=True, timeout=300, check=False)
    if cp.returncode != 0:
        detail = sanitize_text((cp.stderr or cp.stdout or "").strip())[-300:]
        return False, "", "", 0, f"backup_configs.sh failed (exit {cp.returncode}): {detail}"
    after = sorted(
        (p for p in backup_dir.glob("mediaserver_configs_*.tar.gz") if p.name not in before),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not after:
        # Fallback in case same-second overwrite matched an existing archive name
        candidates = sorted(backup_dir.glob("mediaserver_configs_*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
        after = candidates[:1]
    if not after:
        return False, "", "", 0, "backup_configs.sh finished without creating a backup archive"
    archive = after[0]
    ok, sha, count, err = verify_backup_archive(archive, min_sqlite_dbs=min_sqlite_dbs)
    if not ok:
        return False, str(archive), "", count, err
    return True, str(archive), sha, count, ""


def apply_update_plan(
    *,
    confirm_plan: str,
    allow_major: bool = False,
    health_timeout: float = 90.0,
    min_sqlite_dbs: int = 0,
    backup_script: Path | None = None,
    backup_fn: Any = None,
    lang: str = "en",
    poll_interval: float = 1.0,
    **plan_kwargs: Any,
) -> dict[str, Any]:
    """Apply a confirmed update plan sequentially under shared exclusive flock."""
    repo_root = Path(plan_kwargs.get("repo_root", ic.REPO_ROOT)).resolve()
    env_path = Path(plan_kwargs["env_output"]) if plan_kwargs.get("env_output") is not None else (repo_root / ".env")
    state_path = Path(plan_kwargs["state_output"]) if plan_kwargs.get("state_output") is not None else (repo_root / "runtime" / "installer-state.json")
    runner = plan_kwargs.get("runner", subprocess.run)
    http_client = plan_kwargs.get("http_client")

    confirm_norm = (confirm_plan or "").strip().lower()
    if not _SHA256_RE.fullmatch(confirm_norm):
        err = "Missing or invalid --confirm-plan <64-hex sha256>."
        return {
            "ok": False,
            "applied": False,
            "exit_code": EXIT_BLOCKED,
            "status": "blocked",
            "error": err,
            **_blocker_fields([err]),
            "rollback_steps": [],
        }

    lock_path = ic.lock_path_for(state_path)
    if lock_path.is_symlink():
        err = f"Lock file is a symlink (refused): {lock_path}"
        return {
            "ok": False,
            "applied": False,
            "exit_code": EXIT_BLOCKED,
            "status": "blocked",
            "error": err,
            **_blocker_fields([err]),
            "rollback_steps": [],
        }
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lfd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            err = f"Another installer/update operation currently holds lock: {lock_path}"
            return {
                "ok": False,
                "applied": False,
                "exit_code": EXIT_BLOCKED,
                "status": "blocked",
                "error": err,
                **_blocker_fields([err]),
                "rollback_steps": [],
            }

        # Re-build complete plan UNDER the lock to eliminate TOCTOU/drift races
        fresh = build_update_plan(**plan_kwargs)
        if fresh["plan_sha256"] != confirm_norm:
            err = "Plan drift detected: current plan_sha256 does not match --confirm-plan. Re-run dry-run and review."
            return {
                "ok": False,
                "applied": False,
                "exit_code": EXIT_BLOCKED,
                "status": "blocked",
                "error": err,
                **_blocker_fields([err, *(fresh.get("blockers") or [])]),
                "plan": fresh,
                "rollback_steps": [],
            }
        if fresh["blockers"]:
            return {
                "ok": False,
                "applied": False,
                "exit_code": EXIT_BLOCKED,
                "status": "blocked",
                "error": "Update blocked by preflight checks.",
                **_blocker_fields(list(fresh["blockers"])),
                "plan": fresh,
                "rollback_steps": [],
            }
        to_update = [s for s in fresh["services"] if s["action"] == "update"]
        if not to_update:
            return {
                "ok": True,
                "applied": False,
                "exit_code": EXIT_OK,
                "status": "noop",
                "plan": fresh,
                "blockers": [],
                "blocker_codes": [],
                "updated_services": [],
                "rollback_steps": [],
            }
        if fresh["has_major"] and not allow_major:
            err = "Major upgrade included in plan; pass --allow-major explicitly after reviewing breaking changes."
            return {
                "ok": False,
                "applied": False,
                "exit_code": EXIT_BLOCKED,
                "status": "blocked",
                "error": err,
                **_blocker_fields([err]),
                "plan": fresh,
                "rollback_steps": [],
            }

        # Mandatory verified backup + separate 0600 .env backup BEFORE touching images or .env
        env_map = ic._parse_env_file_map(env_path)
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_dir = Path(fresh["backup_dir"])
        if backup_fn is not None:
            b_ok, b_archive, b_sha, b_dbs, b_err = backup_fn(fresh)
        else:
            b_ok, b_archive, b_sha, b_dbs, b_err = _run_verified_backup(
                fresh,
                repo_root=repo_root,
                env_map=env_map,
                backup_script=backup_script,
                min_sqlite_dbs=min_sqlite_dbs,
                runner=runner,
            )
        if not b_ok:
            return {
                "ok": False,
                "applied": False,
                "exit_code": EXIT_FAILED,
                "status": "failed",
                "error": f"Mandatory pre-update backup failed (zero changes applied): {b_err}",
                "plan": fresh,
                "rollback_steps": [],
            }

        env_backup_path = backup_dir / f".env.pre-update.{ts}"
        ic._atomic_write_private(env_backup_path, env_path.read_text(encoding="utf-8"))

        jpath = update_journal_path_for(state_path)
        journal: dict[str, Any] = {
            "schema_version": 1,
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "plan_sha256": fresh["plan_sha256"],
            "status": "in_progress",
            "backup_archive": b_archive,
            "backup_sha256": b_sha,
            "backup_sqlite_count": b_dbs,
            "env_backup_path": str(env_backup_path),
            "pre_update_container_ids": dict(fresh["pre_update_container_ids"]),
            "updated_services": [],
            "failed_service": "",
            "error": "",
            "services": [
                {
                    "service": s["service"],
                    "env_var": s["env_var"],
                    "previous_image": s["current_image"],
                    "previous_image_id": s["previous_image_id"],
                    "previous_repo_digests": s["current_repo_digests"],
                    "target_image": s["target_image"],
                    "target_digest": s["target_digest"],
                    "status": "pending",
                    "previous_image_preserved": None,
                }
                for s in to_update
            ],
            "rollback_steps": [],
        }
        ic._atomic_write_private(jpath, json.dumps(journal, indent=2) + "\n")

        prefix_cmd = list(fresh["compose_prefix_cmd"])
        updated_svcs: list[str] = []

        def _fail(svc_plan: dict[str, Any], j_entry: dict[str, Any], err_msg: str) -> dict[str, Any]:
            prev_exists = _inspect_image(svc_plan["previous_image_id"], runner=runner) is not None
            j_entry["status"] = "failed"
            j_entry["previous_image_preserved"] = prev_exists
            rb_steps = format_rollback_steps(
                svc_plan,
                prefix_cmd=prefix_cmd,
                backup_archive=b_archive,
                backup_sha256=b_sha,
                env_backup_path=str(env_backup_path),
                prev_image_exists=prev_exists,
                lang=lang,
            )
            journal["status"] = "failed"
            journal["failed_service"] = svc_plan["service"]
            journal["error"] = sanitize_text(err_msg)
            journal["rollback_steps"] = rb_steps
            ic._atomic_write_private(jpath, json.dumps(journal, indent=2) + "\n")
            return {
                "ok": False,
                "applied": bool(updated_svcs),
                "exit_code": EXIT_FAILED,
                "status": "failed",
                "failed_service": svc_plan["service"],
                "error": journal["error"],
                "previous_image_preserved": prev_exists,
                "backup_archive": b_archive,
                "backup_sha256": b_sha,
                "env_backup_path": str(env_backup_path),
                "journal_path": str(jpath),
                "updated_services": updated_svcs,
                "rollback_steps": rb_steps,
                "plan": fresh,
            }

        for idx, svc_plan in enumerate(to_update):
            svc = svc_plan["service"]
            j_entry = journal["services"][idx]
            target_ref = svc_plan["target_image"]
            target_dig = svc_plan["target_digest"]

            # 1. Pull ONLY exact target immutable image reference
            try:
                cp_pull = runner(["docker", "pull", target_ref], text=True, capture_output=True, timeout=300, check=False)
            except (OSError, subprocess.SubprocessError) as exc:
                return _fail(svc_plan, j_entry, f"docker pull error for {svc}: {sanitize_text(type(exc).__name__)}")
            if cp_pull.returncode != 0:
                detail = sanitize_text((cp_pull.stderr or cp_pull.stdout or "").strip())[-300:]
                return _fail(svc_plan, j_entry, f"docker pull failed for {svc} (exit {cp_pull.returncode}): {detail}")

            # 2. Verify pulled digest & platform match BEFORE modifying .env or container
            new_img = _inspect_image(target_ref, runner=runner)
            if new_img is None:
                return _fail(svc_plan, j_entry, f"unable to inspect pulled image for {svc}")
            new_img_id = str(new_img.get("Id") or "")
            new_digests = list(new_img.get("RepoDigests") or [])
            if not _repo_matches_digest(new_digests, svc_plan["target_repo"], target_dig) and new_img_id != target_dig:
                return _fail(svc_plan, j_entry, f"pulled image digest mismatch for {svc} (expected {target_dig})")
            new_plat = _platform_string(new_img)
            cur_plat = str(svc_plan.get("current_platform") or "")
            if cur_plat and new_plat and new_plat != cur_plat:
                return _fail(svc_plan, j_entry, f"platform mismatch for {svc}: current={cur_plat}, pulled={new_plat}")

            # 3. Update ONLY this service's IMAGE key in .env atomically (0600)
            try:
                update_env_image_key(env_path, svc_plan["env_var"], target_ref)
            except (OSError, ValueError) as exc:
                return _fail(svc_plan, j_entry, f"failed updating .env for {svc}: {sanitize_text(str(exc))}")

            # 4. Recreate ONLY this single service (--no-deps --pull never)
            try:
                cp_up = runner(
                    [*prefix_cmd, "up", "-d", "--no-deps", "--pull", "never", svc],
                    text=True,
                    capture_output=True,
                    timeout=180,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return _fail(svc_plan, j_entry, f"docker compose up error for {svc}: {sanitize_text(type(exc).__name__)}")
            if cp_up.returncode != 0:
                detail = sanitize_text((cp_up.stderr or cp_up.stdout or "").strip())[-300:]
                return _fail(svc_plan, j_entry, f"docker compose up failed for {svc} (exit {cp_up.returncode}): {detail}")

            # 5. Wait for exact image ID, healthcheck, and strict local HTTP probe
            healthy, _new_cid, h_err = _wait_service_healthy(
                prefix_cmd=prefix_cmd,
                service=svc,
                expected_image_id=new_img_id,
                has_healthcheck=bool(svc_plan.get("has_healthcheck")),
                env_map=ic._parse_env_file_map(env_path),
                runner=runner,
                http_client=http_client,
                health_timeout=health_timeout,
                poll_interval=poll_interval,
            )
            if not healthy:
                return _fail(svc_plan, j_entry, f"post-update verification failed for {svc}: {h_err}")

            # 6. Verify NO sibling container in this Compose project was recreated unexpectedly (fail-closed)
            try:
                cp_chk = runner([*prefix_cmd, "ps", "--all", "--format", "json"], text=True, capture_output=True, timeout=15, check=False)
            except (OSError, subprocess.SubprocessError) as exc:
                return _fail(svc_plan, j_entry, f"post-update sibling check error for {svc}: {sanitize_text(type(exc).__name__)}")
            if cp_chk.returncode != 0:
                return _fail(svc_plan, j_entry, f"post-update sibling check failed for {svc} (exit {cp_chk.returncode})")
            post_rows = doctor.parse_compose_ps_json(cp_chk.stdout)
            for pr in post_rows:
                psvc = str(pr.get("Service") or "").strip()
                pcid = str(pr.get("ID") or "").strip()
                if psvc and psvc != svc and psvc in journal["pre_update_container_ids"]:
                    if pcid != journal["pre_update_container_ids"][psvc]:
                        return _fail(
                            svc_plan,
                            j_entry,
                            f"unexpected recreate of sibling service '{psvc}' detected while updating '{svc}'",
                        )
            journal["pre_update_container_ids"][svc] = str(
                (doctor._match_service_row(svc, post_rows) or {}).get("ID") or ""
            )

            prev_exists = _inspect_image(svc_plan["previous_image_id"], runner=runner) is not None
            j_entry["status"] = "updated"
            j_entry["new_image_id"] = new_img_id
            j_entry["previous_image_preserved"] = prev_exists
            updated_svcs.append(svc)
            journal["updated_services"] = list(updated_svcs)
            ic._atomic_write_private(jpath, json.dumps(journal, indent=2) + "\n")

        journal["status"] = "completed"
        ic._atomic_write_private(jpath, json.dumps(journal, indent=2) + "\n")
        return {
            "ok": True,
            "applied": True,
            "exit_code": EXIT_OK,
            "status": "completed",
            "backup_archive": b_archive,
            "backup_sha256": b_sha,
            "backup_sqlite_count": b_dbs,
            "env_backup_path": str(env_backup_path),
            "journal_path": str(jpath),
            "updated_services": updated_svcs,
            "rollback_steps": [],
            "plan": fresh,
        }
    finally:
        try:
            fcntl.flock(lfd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lfd)


def _format_human_plan(plan: dict[str, Any], *, lang: str) -> str:
    t = _TEXT[lang]
    lines = [
        f"=== {t['title']} ===",
        t["dry_run"],
        f"{t['plan_hash']}: {plan['plan_sha256']}",
        t[f"status_{plan['status']}"],
        "",
        f"{t['services']}:",
    ]
    for s in plan.get("services", []):
        lines.append(
            f"  - {s['service']} [{s['action'].upper()} / {s['upgrade_kind']} / risk={s['risk_level']}]: "
            f"{s['current_image']} -> {s['target_image'] or '(missing)'} (platform={s['current_platform'] or 'unknown'})"
        )
    if plan.get("active_checks"):
        lines.append("")
        lines.append(f"{t['active_checks']}:")
        for ac in plan["active_checks"]:
            lines.append(f"  - {ac['service']} ({ac['check']}): {ac['status'].upper()} ({_loc_msg(str(ac['detail']), lang)})")
    if plan.get("risks"):
        lines.append("")
        lines.append(f"{t['risks']}:")
        for r in plan["risks"]:
            lines.append(f"  - {_loc_msg(str(r), lang)}")
    if plan.get("warnings"):
        lines.append("")
        lines.append(f"{t['warnings']}:")
        for w in plan["warnings"]:
            lines.append(f"  - {_loc_msg(str(w), lang)}")
    if plan.get("blockers"):
        lines.append("")
        lines.append(f"{t['blockers']}:")
        for b in plan["blockers"]:
            lines.append(f"  - {_loc_msg(str(b), lang)}")
    if plan.get("ready_to_apply"):
        lines.append("")
        lines.append(t["next_apply"])
        major_flag = " --allow-major" if plan.get("has_major") else ""
        upd_svcs = [s for s in plan["services"] if s["action"] == "update"]
        svcs = ",".join(s["service"] for s in upd_svcs)
        tgt_flags = " ".join(f"--target {s['service']}={s['target_image']}" for s in upd_svcs)
        lines.append(
            f"  python3 scripts/update_stack.py --services {svcs} {tgt_flags} --apply --confirm-plan {plan['plan_sha256']}{major_flag} --lang {lang}"
        )
    return "\n".join(lines) + "\n"


def _format_human_apply(res: dict[str, Any], *, lang: str) -> str:
    t = _TEXT[lang]
    st_key = "status_applied" if res["status"] == "completed" else (
        "status_noop" if res["status"] == "noop" else ("status_blocked" if res["status"] == "blocked" else "status_failed")
    )
    lines = [
        f"=== {t['title']} ===",
        t["apply_mode"],
        t[st_key],
    ]
    if res.get("backup_archive"):
        lines.append(f"{t['backup']}: {res['backup_archive']} (sha256={res.get('backup_sha256', '')})")
    if res.get("updated_services"):
        lines.append(f"{t['services']}: {', '.join(res['updated_services'])}")
    if res.get("error"):
        err_label = "Fehler" if lang == "de" else "Error"
        lines.append(f"{err_label}: {_loc_msg(str(res['error']), lang)}")
    if res.get("previous_image_preserved") is not None:
        lines.append(t["prev_preserved"].format(status=res["previous_image_preserved"]))
    if res.get("rollback_steps"):
        lines.append("")
        lines.append(f"{t['rollback']}:")
        lines.extend(f"  {step}" for step in res["rollback_steps"])
    shown_blockers = res.get("blockers") or ((res.get("plan") or {}).get("blockers") or [])
    if shown_blockers:
        lines.append("")
        lines.append(f"{t['blockers']}:")
        for b in shown_blockers:
            lines.append(f"  - {_loc_msg(str(b), lang)}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Controlled, dry-run-default container update workflow (digest-pinned, backup-gated, zero prune)."
    )
    parser.add_argument("--project-dir", type=Path, default=SCRIPT_DIR.parent)
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--state-file", type=Path, default=None)
    parser.add_argument("--compose-file", type=Path, default=None)
    parser.add_argument("--policy", type=Path, default=None)
    parser.add_argument("--backup-dir", type=Path, default=None)
    parser.add_argument("--services", required=True, help="Comma-separated list of explicitly selected active services.")
    parser.add_argument("--target", action="append", default=[], help="Explicit target: service=repo[:tag]@sha256:<64hex>")
    parser.add_argument("--targets-file", type=Path, default=None, help="JSON mapping service -> pinned image ref.")
    parser.add_argument("--diun-pending", type=Path, default=None, help="Optional Diun JSONL file for digest-pinned candidates.")
    parser.add_argument("--min-backup-free-mib", type=int, default=512)
    parser.add_argument("--min-sqlite-dbs", type=int, default=0)
    parser.add_argument("--health-timeout", type=float, default=90.0)
    parser.add_argument("--dry-run", action="store_true", help="Read-only preview (default).")
    parser.add_argument("--apply", action="store_true", help="Apply ONLY the exact plan matching --confirm-plan.")
    parser.add_argument("--confirm-plan", default="", help="Exact plan_sha256 from a reviewed dry-run.")
    parser.add_argument("--allow-major", action="store_true", help="Explicitly permit a major version upgrade.")
    parser.add_argument("--ack-previous-failure", action="store_true", help="Acknowledge a prior failed update journal after review.")
    parser.add_argument("--yes", action="store_true", help="Required for non-interactive --apply alongside --confirm-plan.")
    parser.add_argument("--lang", choices=("en", "de"), default="en")
    parser.add_argument("--json", action="store_true", help="Emit language-independent JSON output.")
    args = parser.parse_args(argv)

    services = [s.strip() for s in args.services.split(",") if s.strip()]
    plan_kwargs: dict[str, Any] = {
        "repo_root": args.project_dir,
        "env_output": args.env_file,
        "state_output": args.state_file,
        "compose_file": args.compose_file,
        "policy_path": args.policy,
        "backup_dir_override": args.backup_dir,
        "services": services,
        "target_args": args.target,
        "targets_file": args.targets_file,
        "diun_pending": args.diun_pending,
        "min_backup_free_mib": args.min_backup_free_mib,
        "ack_previous_failure": args.ack_previous_failure,
    }

    if not args.apply or args.dry_run:
        plan = build_update_plan(**plan_kwargs)
        if args.json:
            print(json.dumps(plan, indent=2))
        else:
            sys.stdout.write(_format_human_plan(plan, lang=args.lang))
        return EXIT_BLOCKED if plan["blockers"] else EXIT_OK

    # Apply path: require explicit CONFIRM (interactive) or --yes (non-interactive)
    if not args.confirm_plan:
        err = "--apply requires --confirm-plan <plan_sha256> from a reviewed dry-run."
        err_obj = {
            "ok": False,
            "applied": False,
            "exit_code": EXIT_BLOCKED,
            "status": "blocked",
            "error": err,
            **_blocker_fields([err]),
            "rollback_steps": [],
        }
        if args.json:
            print(json.dumps(err_obj, indent=2))
        else:
            sys.stdout.write(_format_human_apply(err_obj, lang=args.lang))
        return EXIT_BLOCKED

    if not args.yes:
        if not sys.stdin.isatty():
            err = "Non-interactive --apply requires --yes alongside --confirm-plan."
            err_obj = {
                "ok": False,
                "applied": False,
                "exit_code": EXIT_BLOCKED,
                "status": "blocked",
                "error": err,
                **_blocker_fields([err]),
                "rollback_steps": [],
            }
            if args.json:
                print(json.dumps(err_obj, indent=2))
            else:
                sys.stdout.write(_format_human_apply(err_obj, lang=args.lang))
            return EXIT_BLOCKED
        answer = input(_TEXT[args.lang]["prompt"].format(hash=args.confirm_plan[:12])).strip()
        if answer != "CONFIRM":
            print(_TEXT[args.lang]["aborted"])
            return EXIT_OK

    res = apply_update_plan(
        confirm_plan=args.confirm_plan,
        allow_major=args.allow_major,
        health_timeout=args.health_timeout,
        min_sqlite_dbs=args.min_sqlite_dbs,
        lang=args.lang,
        **plan_kwargs,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        sys.stdout.write(_format_human_apply(res, lang=args.lang))
    return int(res["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
