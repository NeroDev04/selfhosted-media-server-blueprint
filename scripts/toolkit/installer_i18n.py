"""Centralized DE/EN translation helper for scripts/install.py (presentation layer only).

Design invariants:
  - English (``en``) is the default and canonical source language.
  - ``installer_schema.json``, ``installer_core.py``, validation logic, IDs,
    defaults, and machine-readable ``--json`` outputs stay 100% unchanged and
    language-independent.
  - German (``de``) strings live in ``installer_i18n_de.json`` so both the CLI
    and a future web control panel can reuse the same translation catalog.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import re
from typing import Any

SUPPORTED_LANGS: tuple[str, ...] = ("en", "de")
DEFAULT_LANG = "en"
DE_CATALOG_PATH = Path(__file__).resolve().with_name("installer_i18n_de.json")

UI_STRINGS_EN: dict[str, str] = {
    "welcome_title": "=== Self-Hosted Media Server Blueprint - Guided Linux Installer ===",
    "safe_defaults_header": "Safe defaults enabled:",
    "safe_bullet_1": "  - Zero remote scripts, zero sudo calls, zero firewall changes.",
    "safe_bullet_2": "  - Never asks for, stores, or prints API keys, passwords, or tokens.",
    "safe_bullet_3": "  - Reviews the full plan before asking for confirmation to write anything.",
    "lang_hint": "  - Language: English (default; pass --lang de for German).",
    "step1_title": "\n=== Step 1: Host & Prerequisite Check ===",
    "host_line": "Host: {os} / {machine} | Python {python}",
    "hw_line": "CPU: {cpu} cores | RAM: {ram} MiB | Free /: {free} GiB | Recommended tier: {tier}",
    "ids_line": "IDs: PUID={puid} PGID={pgid} DOCKER_GID={dgid} video={vgid} render={rgid} | Suggested GPU: {gpu}",
    "resume_prompt": "\nFound previous installer state at {path}. Resume from it?",
    "resume_loaded": "Loaded previous non-secret selections.",
    "resume_invalid": "[WARN] Ignoring invalid state file ({err}); starting from safe defaults.",
    "step2_title": "\n=== Step 2: Base Setup & Storage Paths ===",
    "storage_check": "  Storage check: {reason}",
    "step3_title": "\n=== Step 3: Optional Stack Profiles (Core Jellyfin Is Always Included) ===",
    "review_profiles_prompt": "Review and select optional profiles?",
    "enable_profile_prompt": "Enable profile '{id}'?",
    "step4_title": "\n=== Step 4: Optional Compose Overlays ===",
    "review_overlays_prompt": "Review optional overlays (GPU transcoding, EBML integrity hooks, thermal limiter)?",
    "overlay_skip": "\n  [SKIP] {title} (requires profile: {req})",
    "overlay_suggested": "\n  [SUGGESTED] Detected matching hardware for '{id}'.",
    "enable_overlay_prompt": "Enable overlay '{id}'?",
    "step5_title": "\n=== Step 5: Optional Advanced Settings (All Risky Options Stay OFF by Default) ===",
    "customize_advanced_prompt": "Customize advanced opt-in features (integrity, notifications, automation, retention, backups, maintenance)?",
    "set_bool_prompt": "Set '{id}' = true?",
    "choose_enum_prompt": "Choose '{id}' ({choices})",
    "value_range_prompt": "Value for '{id}' ({min}..{max})",
    "invalid_int_warn": "  [WARN] Invalid integer; keeping {cur}.",
    "invalid_float_warn": "  [WARN] Invalid number; keeping {cur}.",
    "step6_title": "\n=== Step 6: Local Directory Preparation ===",
    "prepare_dirs_prompt": "Create local stack directories via scripts/setup_host.sh when applying?",
    "create_canary_prompt": "Also create DATA_ROOT/.mount_ok canary? (Verify real MEDIA_DIR mount manually too!)",
    "card_header": "\n  • {title} (id: {id}, risk: {risk}, default: {default}){state}",
    "card_purpose": "    Purpose:       {text}",
    "card_prereqs": "    Prerequisites: {text}",
    "card_impact": "    Impact:        {text}",
    "plan_title": "\n=== Installation Plan Summary ===",
    "plan_schema_version": "Schema version:   {val}",
    "plan_mode_dry": "DRY-RUN (no files modified)",
    "plan_mode_apply": "APPLY (confirmed writes)",
    "plan_mode": "Mode:             {val}",
    "plan_env_exists": " (exists!)",
    "plan_env_new": " (new)",
    "plan_env": "Target .env:      {path}{tag}",
    "plan_preserved_secrets": "Existing secrets: {count} local secret key(s) will be preserved untouched",
    "plan_state": "State file:       {path} (mode 0600, zero secrets)",
    "plan_tier": "Resource tier:    {tier} (Jellyfin mem={mem}, cpus={cpus})",
    "plan_none_jf": "none (Jellyfin core only)",
    "plan_none": "none",
    "plan_profiles": "Profiles:         {val}",
    "plan_overlays": "Overlays:         {val}",
    "plan_compose_cmd": "Compose command:  {cmd}",
    "plan_dirs": "Directories:      {count} path(s) via scripts/setup_host.sh",
    "plan_overrides": "Env overrides:    {count} non-default setting(s) (zero secrets shown)",
    "plan_warnings": "\nWarnings:",
    "plan_confirmations": "\nRisky / Security-Sensitive Selections Requiring Confirmation:",
    "plan_errors": "\nValidation Errors:",
    "validation_failed_exit": "\nConfiguration has validation errors. No changes were written.",
    "apply_now_prompt": "\nApply this configuration now? (No = exit in dry-run mode)",
    "dry_run_complete": "\n[DRY-RUN] Complete. No files or directories were modified.",
    "dry_run_no_changes": "\n[DRY-RUN] No files or directories were modified.",
    "overwrite_prompt": "\n{path} already exists. Create a 0600 backup and update it while preserving local secrets?",
    "overwrite_refused": "Refused to overwrite existing .env. No changes were written.",
    "confirm_risky_prompt": "Type 'CONFIRM' to acknowledge the risky/security-sensitive options listed above",
    "confirm_risky_refused": "Confirmation not given. No changes were written.",
    "final_confirm_prompt": "\nFinal confirmation: write {env_path} and {state_path} (mode 0600)?",
    "aborted_no_changes": "Aborted. No files or directories were modified.",
    "aborted_by_user": "\nAborted by user. No files or directories were modified.",
    "saved_title": "\n=== Installation Configuration Saved ===",
    "applied_title": "\n=== Applied ===",
    "optional_start_prompt": "\nOptional: start the selected Docker Compose stack now (only selected profiles/overlays)?",
    "start_ok": "\n[OK] Started selected stack: {cmd}",
    "start_aborted": "\n[ABORTED] Stack was NOT started.",
    "manual_steps_title": "\n=== Manual Next Steps ===",
    "abort_suffix": " (or 'q' to abort)",
    "unknown": "unknown",
    "list_header": "Installer schema v{version} — Available Opt-Ins:",
    "list_profiles": "\n[Profiles]",
    "list_overlays": "\n[Overlays]",
    "list_options": "\n[Environment Options]",
    "list_host_actions": "\n[Host Actions]",
    "config_valid": "Configuration is valid.",
    "err_schema_load": "ERROR: Failed to load installer schema: {err}",
    "err_non_int_apply_yes": "Non-interactive --apply requires --yes (and --confirm-risky for risky options).",
    "err_start_requires_apply": "--start-stack requires --apply --yes; refusing to start containers in dry-run mode.",
    "err_prefix": "ERROR: {msg}",
    "doctor_title": "=== Self-Hosted Media Server Blueprint - Read-Only Doctor ===",
    "doctor_state_line": "Install state:    {state} (exit={code})",
    "doctor_state_healthy": "healthy",
    "doctor_state_unhealthy": "unhealthy",
    "doctor_state_inconsistent": "inconsistent",
    "doctor_state_incomplete": "incomplete (resume required)",
    "doctor_state_not_installed": "not_installed",
    "doctor_state_unknown": "unknown",
    "doctor_recovery_line": "Recovery marker:  install_in_progress=true (last phase: {phase})",
    "doctor_secrets_title": "\nLocal secret presence (values never read out or displayed):",
    "doctor_secret_present": "present",
    "doctor_secret_missing": "missing",
    "doctor_services_title": "\nSelected project services (docker compose ps):",
    "doctor_oneshot_tag": "one-shot",
    "doctor_http_title": "\nLocal HTTP checks (loopback known services only):",
    "doctor_jf_libs_title": "\nJellyfin library real-time monitoring (read-only):",
    "doctor_jf_libs_no_key": "JELLYFIN_API_KEY not set — skipped library monitoring check.",
    "doctor_jf_libs_unavailable": "Unable to read /Library/VirtualFolders (check API key and Jellyfin status).",
    "doctor_jf_libs_missing": "No movies or tvshows library found yet.",
    "doctor_jf_rt_on": "EnableRealtimeMonitor=true",
    "doctor_jf_rt_off": "EnableRealtimeMonitor=false (local drives: enable; NFS/SMB: manual/12h fallback)",
    "doctor_jf_rt_unknown": "EnableRealtimeMonitor=unknown",
    "doctor_fis_title": "\nJellyfin first-import library scan state (read-only):",
    "doctor_issues_title": "\nIssues:",
    "doctor_next_steps_title": "\nSafe manual next steps:",
    "doctor_port_note": "\nNote: Own running services occupying their configured ports are expected and never reported as conflicts.",
    "recovery_incomplete_warn": "\n[WARN] Previous apply is incomplete (phase={phase}). Run `python3 scripts/install.py --doctor` and explicitly pass `--resume` to continue.",
}

BADGES_EN: dict[str, str] = {
    "ok": "[OK]     ",
    "warn": "[WARN]   ",
    "missing": "[MISSING]",
    "info": "[INFO]   ",
    "enabled": " [ENABLED]",
    "off": " [OFF]",
}

_DE_MSG_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"^Start your selected stack manually after review: (.+)$"),
        r"Ausgewählten Stack nach Prüfung manuell starten: \1",
    ),
    (
        re.compile(r"^Host port conflict on port (\d+): shared by ([^()]+) \(([^)]+)\)\. Assign a unique host port to each selected service \(internal container ports stay unchanged\)\.$"),
        r"Host-Port-Konflikt auf Port \1: doppelt belegt durch \2 (\3). Jeder ausgewählte Dienst benötigt einen eindeutigen Host-Port (interne Container-Ports bleiben unverändert).",
    ),
    (
        re.compile(r"^Invalid port value for ([A-Z0-9_]+)\.$"),
        r"Ungültiger Portwert für \1.",
    ),
    (
        re.compile(r"^Port out of range for ([A-Z0-9_]+) \(must be 1\.\.65535\)\.$"),
        r"Port außerhalb des zulässigen Bereichs für \1 (1..65535).",
    ),
    (
        re.compile(r"^Fixed container name collision: '([^']+)' already exists under project '([^']+)' \(expected '([^']+)'\)\. Stop/remove the conflicting stack or run on an isolated host/daemon\.$"),
        r"Feste Containernamen-Kollision: '\1' existiert bereits unter Projekt '\2' (erwartet '\3'). Konflikt-Stack stoppen/entfernen oder auf isoliertem Host/Daemon betreiben.",
    ),
    (
        re.compile(r"^Fixed network name collision: '([^']+)' already exists under project '([^']+)' \(expected '([^']+)'\)\. Stop/remove the conflicting stack or run on an isolated host/daemon\.$"),
        r"Feste Netznamen-Kollision: '\1' existiert bereits unter Projekt '\2' (erwartet '\3'). Konflikt-Stack stoppen/entfernen oder auf isoliertem Host/Daemon betreiben.",
    ),
    (
        re.compile(r"^Unable to verify fixed container name collisions \((.+)\)\.$"),
        r"Feste Containernamen-Kollisionen nicht prüfbar (\1).",
    ),
    (
        re.compile(r"^Unable to verify fixed network name collision for '([^']+)' \((.+)\)\.$"),
        r"Feste Netznamen-Kollision für '\1' nicht prüfbar (\2).",
    ),
    (
        re.compile(r"^Option '([^']+)' requires profile '([^']+)'\.$"),
        r"Option '\1' benötigt Profil '\2'.",
    ),
    (
        re.compile(r"^Option '([^']+)' requires option '([^']+)' to be enabled\.$"),
        r"Option '\1' benötigt die aktivierte Option '\2'.",
    ),
    (
        re.compile(r"^Option '([^']+)' requires option '([^']+)' to equal '([^']+)'\.$"),
        r"Option '\1' erfordert Option '\2' = '\3'.",
    ),
    (
        re.compile(r"^Option '([^']+)' requires overlay '([^']+)'\.$"),
        r"Option '\1' benötigt Overlay '\2'.",
    ),
    (
        re.compile(r"^Overlay '([^']+)' requires at least one of these profiles: (.+)\.$"),
        r"Overlay '\1' benötigt mindestens eines dieser Profile: \2.",
    ),
    (
        re.compile(r"^Overlay '([^']+)' requires profile '([^']+)'\.$"),
        r"Overlay '\1' benötigt Profil '\2'.",
    ),
    (
        re.compile(r"^Overlays '([^']+)' and '([^']+)' conflict and cannot both be enabled\.$"),
        r"Overlays '\1' und '\2' stehen im Konflikt und können nicht gleichzeitig aktiviert werden.",
    ),
    (
        re.compile(r"^Host action '([^']+)' requires '([^']+)' to be enabled\.$"),
        r"Host-Aktion '\1' benötigt '\2'.",
    ),
    (
        re.compile(r"^Unknown profile: (.+)$"),
        r"Unbekanntes Profil: \1",
    ),
    (
        re.compile(r"^Unknown overlay: (.+)$"),
        r"Unbekanntes Overlay: \1",
    ),
    (
        re.compile(r"^Profile '([^']+)' requires non-empty local setting '([^']+)' in (.+)\.$"),
        r"Profil '\1' benötigt den nicht-leeren lokalen Eintrag '\2' in \3.",
    ),
    (
        re.compile(r"^Profile '([^']+)' requires Caddyfile at (.+) \(copy from templates/caddy/Caddyfile\.example\)\.$"),
        r"Profil '\1' benötigt das Caddyfile unter \2 (aus templates/caddy/Caddyfile.example kopieren).",
    ),
    (
        re.compile(r"^Profile 'quality-profiles' requires non-empty local setting 'RECYCLARR_API_KEY' \(>=32 chars, e\.g\. openssl rand -hex 32\) or 'RECYCLARR_API_KEY_FILE' in (.+)\.$"),
        r"Profil 'quality-profiles' benötigt lokal 'RECYCLARR_API_KEY' (>=32 Zeichen, z. B. openssl rand -hex 32) oder 'RECYCLARR_API_KEY_FILE' in \1.",
    ),
    (
        re.compile(r"^Profile 'quality-profiles' setting 'RECYCLARR_API_KEY' must be at least 32 characters \(value withheld; generate locally with openssl rand -hex 32\)\.$"),
        r"Profil 'quality-profiles': 'RECYCLARR_API_KEY' muss mindestens 32 Zeichen lang sein (Wert verborgen; lokal mit openssl rand -hex 32 erzeugen).",
    ),
    (
        re.compile(r"^Profile 'quality-profiles' has no (.+) yet \(configure it and restart recyclarr before syncing\)\.$"),
        r"Profil 'quality-profiles' hat noch keine \1 (vor dem Sync anlegen und recyclarr neu starten).",
    ),
    (
        re.compile(r"^Profile 'quality-profiles' has no (.+) yet \(one-shot container will exit until configured\)\.$"),
        r"Profil 'quality-profiles' hat noch keine \1 (One-Shot-Container beendet sich bis zur Konfiguration).",
    ),
    (
        re.compile(r"^Missing mount canary in DATA_ROOT: (.+)$"),
        r"Fehlende Mount-Canary in DATA_ROOT: \1",
    ),
    (
        re.compile(r"^Missing mount canary in MEDIA_DIR: (.+)$"),
        r"Fehlende Mount-Canary in MEDIA_DIR: \1",
    ),
    (
        re.compile(r"^Missing Compose file: (.+)$"),
        r"Fehlende Compose-Datei: \1",
    ),
    (
        re.compile(r"^Environment file missing or symlink: (.+)$"),
        r"Umgebungsdatei fehlt oder ist ein Symlink: \1",
    ),
    (
        re.compile(r"^MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true requires distinct devices \((.+)\)\.$"),
        r"MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true erfordert getrennte Laufwerke (\1).",
    ),
    (
        re.compile(r"^MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true but DATA_ROOT and MEDIA_DIR currently share a device \((.+)\)\. Mount a dedicated media drive before starting containers or set this to false for single-disk testing\.$"),
        r"MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true, aber DATA_ROOT und MEDIA_DIR teilen sich dasselbe Laufwerk (\1). Vor dem Start ein separates Medienlaufwerk mounten oder für Ein-Platten-Tests false setzen.",
    ),
    (
        re.compile(r"^Generated Compose configuration failed validation: (.+)$"),
        r"Generierte Compose-Konfiguration konnte nicht validiert werden: \1",
    ),
    (
        re.compile(r"^base\.bind_address=(.+) exposes ports beyond loopback; ensure firewall/TLS/auth are configured\.$"),
        r"base.bind_address=\1 gibt Ports über Loopback hinaus frei; Firewall/TLS/Auth sicherstellen.",
    ),
    (
        re.compile(r"^Non-loopback BIND_ADDRESS \((.+)\) exposes container ports beyond localhost\.$"),
        r"Nicht-Loopback BIND_ADDRESS (\1) gibt Container-Ports über localhost hinaus frei.",
    ),
    (
        re.compile(r"^docker compose up failed \(exit (\d+)\): (.+)$"),
        r"docker compose up fehlgeschlagen (Exit \1): \2",
    ),
    (
        re.compile(r"^Failed to start stack: (.+)$"),
        r"Stack konnte nicht gestartet werden: \1",
    ),
    (
        re.compile(r"^setup_host\.sh failed \(exit (\d+)\): (.+)$"),
        r"setup_host.sh fehlgeschlagen (Exit \1): \2",
    ),
    (
        re.compile(r"^(.+) already exists\. Refusing to overwrite without --allow-overwrite\.$"),
        r"\1 existiert bereits. Überschreiben ohne --allow-overwrite verweigert.",
    ),
    (
        re.compile(r"^Previous apply is incomplete \(phase=([^)]+)\)\. Run `python3 scripts/install\.py --doctor` and pass `--resume --apply` explicitly with the matching config\.$"),
        r"Ein vorheriges Apply ist unvollständig (Phase=\1). Führe `python3 scripts/install.py --doctor` aus und übergebe explizit `--resume --apply` mit passender Konfiguration.",
    ),
    (
        re.compile(r"^Previous apply did not finish cleanly \(phase=([^)]+)\)\.$"),
        r"Vorheriges Apply wurde nicht sauber beendet (Phase=\1).",
    ),
    (
        re.compile(r"^Required service '([^']+)' container is missing\.$"),
        r"Container für Pflichtdienst '\1' fehlt.",
    ),
    (
        re.compile(r"^Required service '([^']+)' is (.+)\.$"),
        r"Pflichtdienst '\1' hat Zustand \2.",
    ),
    (
        re.compile(r"^Optional one-shot service '([^']+)' has not run yet\.$"),
        r"Optionaler One-Shot-Dienst '\1' wurde noch nicht ausgeführt.",
    ),
    (
        re.compile(r"^One-shot service '([^']+)' exited with state=([^ ]+) code=([^.]+)\.$"),
        r"One-Shot-Dienst '\1' endete mit Zustand=\2 Exitcode=\3.",
    ),
    (
        re.compile(r"^Service '([^']+)' is still starting; re-run doctor shortly\.$"),
        r"Dienst '\1' startet noch; Doctor in Kürze erneut ausführen.",
    ),
    (
        re.compile(r"^Local HTTP (?:health )?check failed for ([^ ]+) \(([^)]+)\)\.$"),
        r"Lokaler HTTP-Check fehlgeschlagen für \1 (\2).",
    ),
    (
        re.compile(r"^Jellyfin library '([^']+)' \(([^)]+)\) has EnableRealtimeMonitor=false — new imports stay hidden until the 12h scan \(even Media/Updated 204\)\. Enable for local drives; on NFS/SMB keep manual/12h fallback\.$"),
        r"Jellyfin-Bibliothek '\1' (\2) hat EnableRealtimeMonitor=false — neue Importe bleiben bis zum 12h-Scan unsichtbar (auch bei Media/Updated 204). Für lokale Laufwerke aktivieren; bei NFS/SMB manuellen Scan/12h-Fallback beibehalten.",
    ),
    (
        re.compile(r"^Jellyfin library '([^']+)' \(([^)]+)\) did not report EnableRealtimeMonitor status\.$"),
        r"Jellyfin-Bibliothek '\1' (\2) hat keinen EnableRealtimeMonitor-Status gemeldet.",
    ),
    (
        re.compile(r"^Unable to read Jellyfin libraries via GET /Library/VirtualFolders \(([^)]+)\); ensure Jellyfin uses Authorization: MediaBrowser Token authentication\.$"),
        r"Jellyfin-Bibliotheken konnten via GET /Library/VirtualFolders nicht gelesen werden (\1); Authentifizierung via Authorization: MediaBrowser Token prüfen.",
    ),
    (
        re.compile(r"^Resume explicitly after review: (.+)$"),
        r"Nach Prüfung explizit fortsetzen: \1",
    ),
    (
        re.compile(r"^Inspect logs: (.+)$"),
        r"Logs prüfen: \1",
    ),
    (
        re.compile(r"^Inspect one-shot logs: (.+)$"),
        r"One-Shot-Logs prüfen: \1",
    ),
    (
        re.compile(r"^Start selected stack: (.+)$"),
        r"Ausgewählten Stack starten: \1",
    ),
    (
        re.compile(r"^Missing nested mountpoint directory: (.+) \(required because /data is mounted read-only; create it or run `([^`]+)`\)\.$"),
        r"Fehlendes verschachteltes Mountpoint-Verzeichnis: \1 (nötig, weil /data read-only gemountet ist; lokal anlegen oder \2 ausführen).",
    ),
    (
        re.compile(r"^Docker daemon is not reachable \(check service status and user permissions\)\.$"),
        r"Docker-Daemon ist nicht erreichbar (Dienststatus und Benutzerrechte prüfen).",
    ),
    (
        re.compile(r"^Docker Compose plugin \('docker compose'\) is not available\.$"),
        r"Docker-Compose-Plugin ('docker compose') ist nicht verfügbar.",
    ),
    (
        re.compile(r"^Rootless Docker detected(.*) with PUID=(\d+): container UIDs map into subuids on the host \(key discovery stays fail-closed on subuid-owned files, and host-owned /data/media dirs appear as 0:0 inside containers\)\. See FIRST_RUN\.md \(Rootless Docker Notes\) — enter API keys manually in 0600 \.env and never use chmod 777\.$"),
        r"Rootless Docker erkannt\1 mit PUID=\2: Container-UIDs werden auf dem Host in Subuids gemappt (Key-Discovery bleibt bei Subuid-Dateien fail-closed, und Host-eigene /data/media-Ordner erscheinen im Container als 0:0). Siehe FIRST_RUN.md (Rootless Docker Notes) — API-Keys manuell in 0600-.env eintragen und niemals chmod 777 nutzen.",
    ),
)

_DE_CACHE: dict[str, Any] | None = None


def load_i18n_catalog(lang: str = DEFAULT_LANG) -> dict[str, Any]:
    """Load the centralized translation catalog for ``en`` or ``de``."""
    global _DE_CACHE
    clean = (lang or DEFAULT_LANG).strip().lower()
    if clean not in SUPPORTED_LANGS:
        raise ValueError(f"Unsupported language {lang!r}; choose from: {', '.join(SUPPORTED_LANGS)}")
    if clean == "en":
        return {"lang": "en", "ui": copy.deepcopy(UI_STRINGS_EN), "badges": copy.deepcopy(BADGES_EN)}
    if _DE_CACHE is None:
        _DE_CACHE = json.loads(DE_CATALOG_PATH.read_text(encoding="utf-8"))
    return _DE_CACHE


def t(key: str, lang: str = DEFAULT_LANG, **kwargs: Any) -> str:
    """Translate a centralized UI string key and format placeholders."""
    cat = load_i18n_catalog(lang)
    tpl = cat.get("ui", {}).get(key) or UI_STRINGS_EN[key]
    return tpl.format(**kwargs) if kwargs else tpl


def badge(name: str, lang: str = DEFAULT_LANG) -> str:
    """Return a translated status badge."""
    cat = load_i18n_catalog(lang)
    return str(cat.get("badges", {}).get(name) or BADGES_EN.get(name, f"[{name.upper()}]"))


def localize_risk(risk_level: str, lang: str = DEFAULT_LANG) -> str:
    """Return a localized risk-level display label (never mutates schema values)."""
    low = (risk_level or "low").lower()
    if lang == "de":
        return str(load_i18n_catalog("de").get("risk_levels", {}).get(low, low.upper()))
    return low.upper()


def localize_entry(group: str, entry: dict[str, Any], lang: str = DEFAULT_LANG) -> dict[str, Any]:
    """Return a localized display copy of a schema entry without modifying canonical fields."""
    out = dict(entry)
    if lang != "de":
        return out
    cat = load_i18n_catalog("de")
    tr = cat.get(group, {}).get(str(entry.get("id")))
    if not isinstance(tr, dict):
        return out
    for field in ("title", "description", "prerequisites", "impact", "manual_steps"):
        if field in tr:
            out[field] = tr[field]
    return out


def localize_prereq_check(check: dict[str, Any], host: dict[str, Any], lang: str = DEFAULT_LANG) -> tuple[str, str]:
    """Return localized ``(title, detail)`` for human prerequisite output."""
    if lang != "de":
        return str(check["title"]), str(check["detail"])
    tr = load_i18n_catalog("de").get("prereq_checks", {}).get(str(check["id"]))
    if not isinstance(tr, dict):
        return str(check["title"]), str(check["detail"])
    title = str(tr.get("title", check["title"]))
    status = str(check.get("status", "ok"))
    detail_tpl = tr.get(f"detail_{status}") or tr.get("detail_ok") or str(check["detail"])
    return title, str(detail_tpl).format(os=host.get("os", ""), machine=host.get("machine", ""), python=host.get("python", ""))


def localize_message(msg: str, lang: str = DEFAULT_LANG, *, schema: dict[str, Any] | None = None) -> str:
    """Translate human-facing error/warning/reason/manual-step messages without touching JSON contracts."""
    if lang != "de" or not msg:
        return msg
    cat = load_i18n_catalog("de")
    exact = cat.get("exact_messages", {})
    if msg in exact:
        return str(exact[msg])
    # Reuse translated manual_steps & impact strings from schema groups when matched verbatim
    if schema is not None:
        for group in ("profiles", "overlays", "options"):
            tr_group = cat.get(group, {})
            for entry in schema.get(group, []):
                eid = str(entry.get("id"))
                tr = tr_group.get(eid)
                if not isinstance(tr, dict):
                    continue
                if msg == entry.get("impact") and tr.get("impact"):
                    return str(tr["impact"])
                src_steps = entry.get("manual_steps") or []
                dst_steps = tr.get("manual_steps") or []
                for s, d in zip(src_steps, dst_steps):
                    if msg == s:
                        return str(d)
    for rx, repl in _DE_MSG_PATTERNS:
        if rx.match(msg):
            return rx.sub(repl, msg)
    return msg
