"use strict";

const WEB_UI = {
  en: {
    login_subtitle: "Local Read-Only Control Panel",
    login_subtitle_apply: "Local Control Panel (Apply Enabled)",
    login_label: "Local session token",
    login_placeholder: "Paste token printed in terminal",
    login_hint: "The one-time token is printed only to the local terminal running scripts/web_panel.py. It is never stored in browser storage.",
    login_submit: "Sign in",
    login_invalid: "Invalid token or too many attempts.",
    nav_dashboard: "Dashboard",
    nav_wizard: "Setup Wizard",
    nav_plan: "Plan Preview",
    nav_export: "Export",
    logout: "Sign out",
    mode_pill: "READ-ONLY / PLAN-ONLY",
    mode_apply_pill: "AUTHORIZED APPLY ENABLED",
    apply_panel_heading: "Local Apply & Optional Start",
    apply_badge_off: "DISABLED (READ-ONLY)",
    apply_badge_on: "ENABLED (--enable-apply)",
    apply_disabled_hint: "Read-only mode active. Restart locally with: python3 scripts/web_panel.py --enable-apply (loopback only, no raw Docker socket).",
    apply_step1_heading: "Step 1 — Apply Config (0600 .env & State)",
    apply_step1_desc: "Two-step confirmation bound to plan hash and single-use nonce. Never runs host setup scripts or prints secrets.",
    prepare_apply_btn: "Prepare Apply Preview",
    apply_overwrite_lbl: "Create 0600 backup and update existing .env (preserve local secrets)",
    apply_risk_lbl: "Type CONFIRM to acknowledge risky/security-sensitive options",
    apply_confirm_lbl: "I reviewed the plan and authorize writing .env and state files (0600)",
    execute_apply_btn: "Apply Exact Plan",
    apply_ok: "Applied exact plan ({hash}). Check readiness in Step 2 before optionally starting.",
    apply_actions_lbl: "Applied actions:",
    apply_err_prefix: "Apply blocked/failed: {err}",
    busy_preparing: "Checking…",
    busy_applying: "Applying configuration…",
    busy_starting: "Starting stack (image pull may take 1–2 min)…",
    busy_previewing: "Inspecting local services…",
    busy_bootstrapping: "Applying API links…",
    busy_exporting: "Preparing export…",
    free_on_root: "free on /",
    start_step2_heading: "Step 2 — Optional Stack Start (Default OFF)",
    start_step2_desc: "Available only after the exact current plan is applied. Re-checks Docker, Compose config, mount canaries, and secret presence.",
    prepare_start_btn: "Check Readiness & Prepare Start",
    start_confirm_lbl: "I authorize starting ONLY the selected Compose profiles/overlays",
    execute_start_btn: "Start Selected Stack",
    start_ready: "Readiness checks passed. Ready to start only selected profiles/overlays.",
    start_blocked: "Start blocked — prerequisites not met:",
    start_ok: "Started exact selected stack: {cmd}",
    start_err_prefix: "Start blocked/failed: {err}",
    bootstrap_heading: "Step 3 — Optional Local API Linking (bootstrap_stack.py v2)",
    bootstrap_badge_off: "PREVIEW ONLY (READ-ONLY)",
    bootstrap_badge_on: "APPLY ENABLED (--enable-apply)",
    bootstrap_desc: "Run only after your selected services are started and healthy. Links root folders, protection tags, SABnzbd/Jellyfin, and Prowlarr apps with 0 indexers and 0 Usenet servers. Bazarr links only via opt-in; Seerr and Maintainerr stay guided checklists (SERVICE_SETUP.md).",
    bootstrap_discover_lbl: "Opt-in: allow safe local API-key discovery from authorized CONFIG_DIR (kept in backend memory only, never saved to .env or sent to the browser)",
    bootstrap_preset_lbl: "First-run presets (opt-in)",
    bootstrap_preset_none: "None (links & tags only)",
    bootstrap_preset_conservative: "Conservative defaults (Radarr 7.x / Sonarr 4.x / SABnzbd 5.x)",
    bootstrap_preset_desc: "Fills only untouched upstream defaults with 0600 backup; never overwrites custom user settings, auth, Usenet servers, or indexers.",
    bootstrap_preset_lang_lbl: "Preset locale",
    bootstrap_preset_lang_en: "English (keep upstream date/UI defaults)",
    bootstrap_preset_lang_de: "German (DE date/time defaults + SABnzbd UI DE)",
    bootstrap_extras_heading: "Optional separate fine-tuning (all off by default)",
    bootstrap_jf_naming_lbl: "Jellyfin ID naming ([imdbid-] / [tvdbid-]) on untouched Radarr/Sonarr naming only",
    bootstrap_delay_lbl: "Usenet delay profile (minutes, 0 = off, 15–1440)",
    bootstrap_delay_desc: "E.g. 180 for DE-first waiting. Disables bypass-if-highest only on untouched default profile; preserves torrent setting verbatim.",
    bootstrap_delay_err: "Enter 0 (disabled) or a whole number between 15 and 1440.",
    bootstrap_delay_bypass_lbl: "Delay bypass CF score (0 = off, 1–100000)",
    bootstrap_delay_bypass_desc: "Requires delay minutes > 0. Sets bypassIfAboveCustomFormatScore (e.g. 10000); preserves torrent settings.",
    bootstrap_delay_bypass_err: "Enter 0 (disabled) or a whole number between 1 and 100000 (requires delay minutes > 0).",
    bootstrap_jf_realtime_lbl: "Separate opt-in: enable Jellyfin EnableRealtimeMonitor on existing libraries (LOCAL drives only — not NFS/SMB)",
    bootstrap_sab_host_lbl: "Separate opt-in: add exact internal hostname (e.g. 'sabnzbd') to SABnzbd host_whitelist (never wildcard, host check stays ON)",
    bootstrap_sab_low_impact_lbl: "SABnzbd 5.x low-impact/safety (ignore_samples, no_dupes=2 pause, no_smart_dupes=2 pause, pause_on_post_processing, nice -n 19, ionice -c3)",
    bootstrap_sab_safety_lbl: "Separate opt-in: verify/enforce portable SABnzbd 5.x integrity defaults (safe_postproc, sfv_check, fail_hopeless_jobs, deobfuscate, enable_par_cleanup, flat_unpack=0, folder_rename, direct_unpack=0)",
    bootstrap_prowlarr_anime_lbl: "Separate opt-in: set Sonarr animeSyncCategories=[5070] in Prowlarr (0 indexers created; keeps custom categories)",
    bootstrap_bazarr_link_lbl: "Separate opt-in: link Bazarr 1.x to Radarr/Sonarr only (0 subtitle providers, 0 profiles, .env unchanged)",
    bootstrap_bazarr_defaults_lbl: "Separate opt-in: safe provider-free Bazarr 1.x general defaults (auto_update=false, utf8_encode, embedded subs, subfolder=current; 0 providers, 0 auth changes)",
    bootstrap_arr_unmonitor_lbl: "Separate opt-in: autoUnmonitorPreviouslyDownloaded* (prevents re-download after manual/retention deletion)",
    bootstrap_arr_empty_dirs_lbl: "Separate opt-in: deleteEmptyFolders (empty folders only during Arr scans; no immediate scan/delete)",
    bootstrap_arr_remove_completed_lbl: "Separate opt-in: removeCompletedDownloads on Radarr/Sonarr SABnzbd client (default off to preserve history)",
    bootstrap_arr_remove_failed_lbl: "Separate opt-in: removeFailedDownloads on Radarr/Sonarr SABnzbd client (default off to preserve diagnostics)",
    bootstrap_preset_backup_note: "Saved non-secret pre-write preset backup snapshot (mode 0600).",
    preview_bootstrap_btn: "Preview API Links",
    bootstrap_confirm_lbl: "I reviewed every planned link above and authorize applying them (0 indexers, .env unchanged)",
    execute_bootstrap_btn: "Apply Exact API Links",
    bootstrap_preview_ok: "Preview ready — {planned} planned, {exists} existing, {missing} missing keys, {manual} manual, {warn} warnings, {err} errors. Zero changes made.",
    bootstrap_preview_none: "Preview complete — 0 changes pending ({exists} existing, {missing} missing keys, {manual} manual, {warn} warnings, {err} errors).",
    bootstrap_apply_ok: "Applied exact previewed links — {created} created, {updated} updated, {exists} existing, 0 indexers, .env unchanged.",
    bootstrap_apply_partial: "Completed with warnings/partial errors — {created} created, {updated} updated, {warn} warnings, {err} error(s). Inspect details below (.env unchanged).",
    bootstrap_warnings_lbl: "Discovery / safety warnings:",
    bootstrap_err_prefix: "API linking blocked/failed: {err}",
    bootstrap_next_steps_lbl: "Guided next steps:",
    bs_exists: "EXISTS",
    bs_planned: "PLANNED",
    bs_created: "CREATED",
    bs_updated: "UPDATED",
    bs_missing_key: "MISSING KEY",
    bs_skipped: "SKIPPED",
    bs_skipped_customized: "CUSTOM KEPT",
    bs_skipped_unsupported_version: "VERSION SKIPPED",
    bs_manual_step_required: "MANUAL STEP",
    bs_warnings: "WARNINGS",
    bs_error: "ERROR",
    kind_root_folder: "Root folder",
    kind_tag: "Tag",
    kind_download_client: "Download client",
    kind_notification: "Notification",
    kind_application: "App link",
    kind_preset: "Preset",
    kind_service: "Service",
    kind_integration: "Integration",
    kind_library_monitor: "Library monitor",
    kind_error: "Error",
    col_service: "Service",
    col_kind: "Type",
    col_target: "Target",
    col_status: "Status",
    col_detail: "Details / Next Step",
    valid_ok: "CONFIG VALID",
    valid_err: "NEEDS FIX",
    title_dashboard: "Dashboard",
    sub_dashboard: "Real host prerequisites, selected stack summary, and safe defaults.",
    title_wizard: "Guided Setup Wizard",
    sub_wizard: "Configure profiles, overlays, and opt-ins using the shared versioned installer schema.",
    title_plan: "Plan Preview",
    sub_plan: "Live validated Compose preview — zero files modified, zero containers started.",
    title_export: "Export Configuration",
    sub_export: "Download secret-free JSON files for repeatable CLI runs.",
    dash_prereq: "Host & Docker Prerequisites",
    dash_selected: "Current Selection",
    dash_roadmap: "Status & Roadmap",
    stat_host: "Host OS",
    stat_resources: "Host Resources",
    stat_docker: "Docker / Compose",
    stat_env: "Local .env Status",
    unknown: "Unknown",
    available: "Available",
    missing: "Missing",
    present: "Present",
    absent: "Not created yet",
    secrets_preserved: "local secret(s) detected (values hidden)",
    profiles_label: "Profiles",
    overlays_label: "Overlays",
    none_jf: "None (Jellyfin core only)",
    none: "None",
    tier_label: "Tier",
    step_base: "1. Base & Paths",
    step_profiles: "2. Profiles",
    step_overlays: "3. Overlays",
    step_options: "4. Opt-In Options",
    step_summary: "5. Summary",
    back: "Back",
    next: "Next",
    purpose: "Purpose",
    prereqs: "Prerequisites",
    impact: "Impact",
    default_lbl: "Default",
    risk_lbl: "Risk",
    copy: "Copy",
    copied: "Copied",
    plan_cmd: "Compose Command Preview",
    plan_overrides: "Changed Non-Default Settings",
    plan_steps: "Next Steps (Run Locally)",
    plan_no_changes: "Using safe defaults — no overrides differ from .env.example.",
    plan_errors: "Validation Errors",
    plan_warnings: "Warnings",
    plan_confirmations: "Risky / Security-Sensitive Selections (Require CONFIRM in CLI)",
    export_cfg: "Secret-Free Config JSON",
    export_cfg_desc: "Reusable directly with: python3 scripts/install.py --config-file installer-config.json --plan",
    export_cfg_btn: "Download installer-config.json",
    export_plan: "Validated Plan JSON",
    export_plan_desc: "Includes command preview, overrides, warnings, and manual next steps — zero secrets or private absolute paths.",
    export_plan_btn: "Download installer-plan.json",
    export_prepared: "Download prepared: {file} ({bytes} bytes). Check your browser download prompt or folder.",
    export_note: "Local CLI Usage",
    col_key: "Env Key",
    col_value: "Value",
  },
  de: {
    login_subtitle: "Lokales Read-only Control Panel",
    login_subtitle_apply: "Lokales Control Panel (Apply aktiv)",
    login_label: "Lokales Sitzungs-Token",
    login_placeholder: "Token aus dem Terminal einfügen",
    login_hint: "Das Einmal-Token wird nur im lokalen Terminal beim Start von scripts/web_panel.py ausgegeben und nie im Browser-Storage gespeichert.",
    login_submit: "Anmelden",
    login_invalid: "Ungültiges Token oder zu viele Versuche.",
    nav_dashboard: "Dashboard",
    nav_wizard: "Setup-Assistent",
    nav_plan: "Plan-Vorschau",
    nav_export: "Export",
    logout: "Abmelden",
    mode_pill: "READ-ONLY / NUR PLANUNG",
    mode_apply_pill: "AUTORISIERTES APPLY AKTIV",
    apply_panel_heading: "Lokales Apply & optionaler Start",
    apply_badge_off: "AUS (READ-ONLY)",
    apply_badge_on: "AKTIV (--enable-apply)",
    apply_disabled_hint: "Read-only-Modus aktiv. Lokal neu starten mit: python3 scripts/web_panel.py --enable-apply (nur Loopback, kein roher Docker-Socket).",
    apply_step1_heading: "Schritt 1 — Konfiguration anwenden (0600 .env & State)",
    apply_step1_desc: "Zweistufige Bestätigung mit Plan-Hash und Einmal-Nonce. Führt keine Host-Setup-Skripte aus und zeigt keine Secrets.",
    prepare_apply_btn: "Apply-Vorschau vorbereiten",
    apply_overwrite_lbl: "0600-Backup anlegen und bestehende .env aktualisieren (lokale Secrets bleiben erhalten)",
    apply_risk_lbl: "CONFIRM eintippen, um riskante/sicherheitsrelevante Optionen zu bestätigen",
    apply_confirm_lbl: "Plan geprüft — Schreiben von .env und State-Dateien (0600) autorisieren",
    execute_apply_btn: "Exakten Plan anwenden",
    apply_ok: "Exakter Plan angewandt ({hash}). Du kannst jetzt in Schritt 2 die Bereitschaft prüfen, bevor du optional startest.",
    apply_actions_lbl: "Ausgeführte Schritte:",
    apply_err_prefix: "Apply blockiert/fehlgeschlagen: {err}",
    busy_preparing: "Prüfe…",
    busy_applying: "Konfiguration wird angewendet…",
    busy_starting: "Stack wird gestartet (Image-Pull kann 1–2 Min. dauern)…",
    busy_previewing: "Prüfe lokale Dienste…",
    busy_bootstrapping: "API-Verknüpfungen werden angewendet…",
    busy_exporting: "Export wird vorbereitet…",
    free_on_root: "frei auf /",
    start_step2_heading: "Schritt 2 — Optionaler Stack-Start (Standard AUS)",
    start_step2_desc: "Erst nach erfolgreichem Apply des exakten Plans verfügbar. Prüft erneut Docker, Compose-Konfiguration, Mount-Canaries und Secret-Präsenz.",
    prepare_start_btn: "Bereitschaft prüfen & Start vorbereiten",
    start_confirm_lbl: "Ich autorisiere das Starten NUR der gewählten Compose-Profile/Overlays",
    execute_start_btn: "Gewählten Stack starten",
    start_ready: "Bereitschaftsprüfung bestanden. Start nur der gewählten Profile/Overlays möglich.",
    start_blocked: "Start blockiert — Voraussetzungen nicht erfüllt:",
    start_ok: "Exakten ausgewählten Stack gestartet: {cmd}",
    start_err_prefix: "Start blockiert/fehlgeschlagen: {err}",
    bootstrap_heading: "Schritt 3 — Optionale lokale API-Verdrahtung (bootstrap_stack.py v2)",
    bootstrap_badge_off: "NUR VORSCHAU (READ-ONLY)",
    bootstrap_badge_on: "APPLY AKTIV (--enable-apply)",
    bootstrap_desc: "Erst ausführen, wenn die gewählten Dienste gestartet und healthy sind. Verknüpft Root-Ordner, Schutz-Tags, SABnzbd/Jellyfin und Prowlarr-Apps mit 0 Indexern und 0 Usenet-Servern. Bazarr nur per Opt-in; Seerr und Maintainerr bleiben geführte Checklisten (SERVICE_SETUP.de.md).",
    bootstrap_discover_lbl: "Opt-in: sichere lokale Key-Erkennung aus autorisiertem CONFIG_DIR erlauben (nur im Backend-RAM, nie in .env gespeichert, nie an den Browser gesendet)",
    bootstrap_preset_lbl: "Erstsetup-Presets (Opt-in)",
    bootstrap_preset_none: "Keine (nur Verknüpfungen & Tags)",
    bootstrap_preset_conservative: "Konservative Defaults (Radarr 7.x / Sonarr 4.x / SABnzbd 5.x)",
    bootstrap_preset_desc: "Setzt nur unveränderte Standardwerte mit 0600-Backup; überschreibt nie eigene Nutzereinstellungen, Auth, Usenet-Server oder Indexer.",
    bootstrap_preset_lang_lbl: "Preset-Sprache",
    bootstrap_preset_lang_en: "Englisch (Standard-Datums-/UI-Werte behalten)",
    bootstrap_preset_lang_de: "Deutsch (DE-Datum/Uhrzeit + SABnzbd-UI Deutsch)",
    bootstrap_extras_heading: "Optionale getrennte Feineinstellungen (Standard: alle aus)",
    bootstrap_jf_naming_lbl: "Jellyfin-ID-Benennung ([imdbid-] / [tvdbid-]) nur bei unverändertem Radarr-/Sonarr-Standard",
    bootstrap_delay_lbl: "Usenet-Delay-Profil (Minuten, 0 = aus, 15–1440)",
    bootstrap_delay_desc: "Z. B. 180 für DE-Wartefenster. Deaktiviert Bypass-bei-höchster-Qualität nur im unveränderten Standardprofil; Torrent-Einstellung bleibt unverändert.",
    bootstrap_delay_err: "Bitte 0 (aus) oder eine ganze Zahl zwischen 15 und 1440 eingeben.",
    bootstrap_delay_bypass_lbl: "Delay-Bypass-CF-Score (0 = aus, 1–100000)",
    bootstrap_delay_bypass_desc: "Erfordert Delay-Minuten > 0. Setzt bypassIfAboveCustomFormatScore (z. B. 10000); Torrent-Einstellungen bleiben unverändert.",
    bootstrap_delay_bypass_err: "Bitte 0 (aus) oder eine ganze Zahl zwischen 1 und 100000 eingeben (erfordert Delay-Minuten > 0).",
    bootstrap_jf_realtime_lbl: "Getrenntes Opt-in: Jellyfin EnableRealtimeMonitor auf bestehenden Bibliotheken aktivieren (nur LOKALE Laufwerke — nicht NFS/SMB)",
    bootstrap_sab_host_lbl: "Getrenntes Opt-in: exakten internen Hostnamen (z. B. 'sabnzbd') zu SABnzbd host_whitelist hinzufügen (kein Wildcard, Host-Prüfung bleibt AN)",
    bootstrap_sab_low_impact_lbl: "SABnzbd 5.x Low-Impact/Sicherheit (ignore_samples, no_dupes=2 Pause, no_smart_dupes=2 Pause, pause_on_post_processing, nice -n 19, ionice -c3)",
    bootstrap_sab_safety_lbl: "Getrenntes Opt-in: portable SABnzbd-5.x-Integritäts-Defaults prüfen/setzen (safe_postproc, sfv_check, fail_hopeless_jobs, deobfuscate, enable_par_cleanup, flat_unpack=0, folder_rename, direct_unpack=0)",
    bootstrap_prowlarr_anime_lbl: "Getrenntes Opt-in: Sonarr animeSyncCategories=[5070] in Prowlarr setzen (0 Indexer angelegt; eigene Kategorien bleiben erhalten)",
    bootstrap_bazarr_link_lbl: "Getrenntes Opt-in: Bazarr 1.x nur mit Radarr/Sonarr verbinden (0 Untertitel-Provider, 0 Profile, .env unverändert)",
    bootstrap_bazarr_defaults_lbl: "Getrenntes Opt-in: provider-freie Bazarr-1.x-Defaults (auto_update=false, utf8_encode, eingebettete Untertitel, subfolder=current; 0 Provider, keine Auth-Änderung)",
    bootstrap_arr_unmonitor_lbl: "Getrenntes Opt-in: autoUnmonitorPreviouslyDownloaded* (verhindert Nachladen nach manueller/Retention-Löschung)",
    bootstrap_arr_empty_dirs_lbl: "Getrenntes Opt-in: deleteEmptyFolders (nur leere Ordner bei Arr-Scans; kein sofortiger Scan/Delete)",
    bootstrap_arr_remove_completed_lbl: "Getrenntes Opt-in: removeCompletedDownloads am Radarr/Sonarr-SABnzbd-Client (Standard aus zum Verlaufserhalt)",
    bootstrap_arr_remove_failed_lbl: "Getrenntes Opt-in: removeFailedDownloads am Radarr/Sonarr-SABnzbd-Client (Standard aus für Fehlerdiagnose)",
    bootstrap_preset_backup_note: "Secret-freier Preset-Backup-Snapshot vor Änderung gespeichert (Modus 0600).",
    preview_bootstrap_btn: "API-Verknüpfungen prüfen (Vorschau)",
    bootstrap_confirm_lbl: "Alle geplanten Verknüpfungen oben geprüft — Anwendung autorisieren (0 Indexer, .env unverändert)",
    execute_bootstrap_btn: "Geprüfte API-Verknüpfungen anwenden",
    bootstrap_preview_ok: "Vorschau bereit — {planned} geplant, {exists} vorhanden, {missing} fehlende Keys, {manual} manuell, {warn} Warnungen, {err} Fehler. Keine Änderungen ausgeführt.",
    bootstrap_preview_none: "Vorschau abgeschlossen — 0 offene Änderungen ({exists} vorhanden, {missing} fehlende Keys, {manual} manuell, {warn} Warnungen, {err} Fehler).",
    bootstrap_apply_ok: "Geprüfte Verknüpfungen angewandt — {created} angelegt, {updated} aktualisiert, {exists} vorhanden, 0 Indexer, .env unverändert.",
    bootstrap_apply_partial: "Mit Warnungen/Teilfehlern abgeschlossen — {created} angelegt, {updated} aktualisiert, {warn} Warnungen, {err} Fehler. Details unten prüfen (.env unverändert).",
    bootstrap_warnings_lbl: "Discovery- / Sicherheitswarnungen:",
    bootstrap_err_prefix: "API-Verdrahtung blockiert/fehlgeschlagen: {err}",
    bootstrap_next_steps_lbl: "Geführte nächste Schritte:",
    bs_exists: "VORHANDEN",
    bs_planned: "GEPLANT",
    bs_created: "ANGELEGT",
    bs_updated: "AKTUALISIERT",
    bs_missing_key: "KEY FEHLT",
    bs_skipped: "ÜBERSPRUNGEN",
    bs_skipped_customized: "EIGEN WERT BEHALTEN",
    bs_skipped_unsupported_version: "VERSION ÜBERSPRUNGEN",
    bs_manual_step_required: "MANUELL",
    bs_warnings: "WARNUNGEN",
    bs_error: "FEHLER",
    kind_root_folder: "Root-Ordner",
    kind_tag: "Tag",
    kind_download_client: "Download-Client",
    kind_notification: "Benachrichtigung",
    kind_application: "App-Link",
    kind_preset: "Preset",
    kind_service: "Dienst",
    kind_integration: "Integration",
    kind_library_monitor: "Bibliotheks-Monitor",
    kind_error: "Fehler",
    col_service: "Dienst",
    col_kind: "Typ",
    col_target: "Ziel",
    col_status: "Status",
    col_detail: "Details / Nächster Schritt",
    valid_ok: "KONFIGURATION GÜLTIG",
    valid_err: "PRÜFUNG NÖTIG",
    title_dashboard: "Dashboard",
    sub_dashboard: "Echte Host-Voraussetzungen, ausgewählter Stack und sichere Standardwerte.",
    title_wizard: "Geführter Setup-Assistent",
    sub_wizard: "Profile, Overlays und Opt-ins auf Basis des gemeinsamen versionierten Schemas.",
    title_plan: "Plan-Vorschau",
    sub_plan: "Live validierte Compose-Vorschau — keine Dateien geändert, keine Container gestartet.",
    title_export: "Konfiguration exportieren",
    sub_export: "Secret-freie JSON-Dateien für wiederholbare CLI-Läufe herunterladen.",
    dash_prereq: "Host- & Docker-Voraussetzungen",
    dash_selected: "Aktuelle Auswahl",
    dash_roadmap: "Status & Roadmap",
    stat_host: "Host-System",
    stat_resources: "Host-Ressourcen",
    stat_docker: "Docker / Compose",
    stat_env: "Lokaler .env-Status",
    unknown: "Unbekannt",
    available: "Verfügbar",
    missing: "Fehlt",
    present: "Vorhanden",
    absent: "Noch nicht angelegt",
    secrets_preserved: "lokale(s) Secret(s) erkannt (Werte verborgen)",
    profiles_label: "Profile",
    overlays_label: "Overlays",
    none_jf: "Keine (nur Basis Jellyfin)",
    none: "Keine",
    tier_label: "Stufe",
    step_base: "1. Basis & Pfade",
    step_profiles: "2. Profile",
    step_overlays: "3. Overlays",
    step_options: "4. Opt-in-Optionen",
    step_summary: "5. Zusammenfassung",
    back: "Zurück",
    next: "Weiter",
    purpose: "Zweck",
    prereqs: "Voraussetzungen",
    impact: "Auswirkung",
    default_lbl: "Standard",
    risk_lbl: "Risiko",
    copy: "Kopieren",
    copied: "Kopiert",
    plan_cmd: "Compose-Befehlsvorschau",
    plan_overrides: "Geänderte Nicht-Standardwerte",
    plan_steps: "Nächste Schritte (lokal ausführen)",
    plan_no_changes: "Sichere Standardwerte aktiv — keine Abweichungen zu .env.example.",
    plan_errors: "Validierungsfehler",
    plan_warnings: "Warnungen",
    plan_confirmations: "Riskante / sicherheitsrelevante Optionen (erfordern CONFIRM in der CLI)",
    export_cfg: "Secret-freie Konfigurations-JSON",
    export_cfg_desc: "Direkt nutzbar mit: python3 scripts/install.py --config-file installer-config.json --plan",
    export_cfg_btn: "installer-config.json herunterladen",
    export_plan: "Validierte Plan-JSON",
    export_plan_desc: "Enthält Befehlsvorschau, Änderungen, Warnungen und nächste Schritte — ohne Secrets oder private absolute Pfade.",
    export_plan_btn: "installer-plan.json herunterladen",
    export_prepared: "Download vorbereitet: {file} ({bytes} Bytes). Browser-Freigabe oder Download-Ordner prüfen.",
    export_note: "Lokale CLI-Nutzung",
    col_key: "Env-Schlüssel",
    col_value: "Wert",
  },
};

const state = {
  lang: "en",
  csrf: "",
  view: "dashboard",
  wizardStep: 0,
  schema: null,
  catalogs: {},
  status: null,
  config: null,
  plan: null,
  applyEnabled: false,
  applyNonce: "",
  applyPlanSha: "",
  appliedPlanSha: "",
  startNonce: "",
  startPlanSha: "",
  bootstrapNonce: "",
  bootstrapPlanSha: "",
  bootstrapLastData: null,
  applyResult: null,
  startReadiness: null,
  startResult: null,
  exportStatus: null,
  bootstrapError: null,
  savedServerApplyEnabled: false,
  loginError: false,
};

function stripTicks(text) {
  return String(text || "").replace(/`/g, "");
}

function pickI18n(i18nObj, fallback) {
  if (i18nObj && typeof i18nObj[state.lang] === "string" && i18nObj[state.lang]) {
    return i18nObj[state.lang];
  }
  return fallback || "";
}

function pickI18nList(i18nObj, fallbackList) {
  const fb = Array.isArray(fallbackList) ? fallbackList : [];
  if (i18nObj && Array.isArray(i18nObj[state.lang]) && i18nObj[state.lang].length === fb.length) {
    return i18nObj[state.lang];
  }
  return fb;
}

function locDetail(detail) {
  const txt = stripTicks(detail || "");
  if (state.lang !== "de" || !txt) return txt;
  return txt
    .replace(/^([A-Z0-9_]+) or ([A-Z0-9_]+) not set$/i, "$1 oder $2 nicht gesetzt")
    .replace(/^([A-Z0-9_]+) not set$/i, "$1 nicht gesetzt")
    .replace(/failed reading ([^(]+)/i, "Lesefehler bei $1")
    .replace(/failed creating ([^(]+)/i, "Fehler beim Anlegen von $1");
}

function locKind(kind) {
  const k = String(kind || "").toLowerCase();
  const key = `kind_${k}`;
  return (WEB_UI[state.lang] && WEB_UI[state.lang][key]) || WEB_UI.en[key] || kind || "";
}

async function withBusyButton(btn, busyKey, fn) {
  if (!btn || btn.disabled) return;
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = ui(busyKey);
  try {
    return await fn();
  } finally {
    btn.textContent = orig;
    btn.disabled = false;
    if (typeof syncBootstrapDelayUi === "function") syncBootstrapDelayUi();
  }
}

function parseBootstrapDelayInput() {
  const input = document.getElementById("bootstrap-delay-input");
  if (!input) return { valid: true, value: 0 };
  if (input.validity && input.validity.badInput) return { valid: false, value: null };
  const raw = String(input.value || "").trim();
  if (!/^\d+$/.test(raw)) return { valid: false, value: null };
  const parsed = Number(raw);
  if (!Number.isSafeInteger(parsed)) return { valid: false, value: null };
  if (parsed !== 0 && (parsed < 15 || parsed > 1440)) return { valid: false, value: null };
  return { valid: true, value: parsed };
}

function parseBootstrapDelayBypassInput(delayVal) {
  const input = document.getElementById("bootstrap-delay-bypass-input");
  if (!input) return { valid: true, value: 0 };
  if (input.validity && input.validity.badInput) return { valid: false, value: null };
  const raw = String(input.value || "").trim();
  if (!/^\d+$/.test(raw)) return { valid: false, value: null };
  const parsed = Number(raw);
  if (!Number.isSafeInteger(parsed)) return { valid: false, value: null };
  if (parsed !== 0 && (parsed < 1 || parsed > 100000 || !delayVal || delayVal <= 0)) {
    return { valid: false, value: null };
  }
  return { valid: true, value: parsed };
}

function syncBootstrapDelayUi() {
  const input = document.getElementById("bootstrap-delay-input");
  const errEl = document.getElementById("bootstrap-delay-error");
  const bpInput = document.getElementById("bootstrap-delay-bypass-input");
  const bpErrEl = document.getElementById("bootstrap-delay-bypass-error");
  const prevBtn = document.getElementById("preview-bootstrap-btn");
  const execBtn = document.getElementById("execute-bootstrap-btn");
  const res = parseBootstrapDelayInput();
  const bpRes = parseBootstrapDelayBypassInput(res.valid ? res.value : 0);
  const allValid = res.valid && bpRes.valid;
  if (input) input.setAttribute("aria-invalid", res.valid ? "false" : "true");
  if (errEl) {
    errEl.textContent = res.valid ? "" : ui("bootstrap_delay_err");
    errEl.classList.toggle("hidden", res.valid);
  }
  if (bpInput) bpInput.setAttribute("aria-invalid", bpRes.valid ? "false" : "true");
  if (bpErrEl) {
    bpErrEl.textContent = bpRes.valid ? "" : ui("bootstrap_delay_bypass_err");
    bpErrEl.classList.toggle("hidden", bpRes.valid);
  }
  if (!allValid) {
    if (prevBtn) prevBtn.disabled = true;
    if (execBtn) execBtn.disabled = true;
  } else {
    if (prevBtn && prevBtn.textContent !== ui("busy_previewing")) prevBtn.disabled = false;
    if (execBtn && execBtn.textContent !== ui("busy_bootstrapping")) execBtn.disabled = false;
  }
  return { valid: allValid, value: res.value, bypassValue: bpRes.value };
}

function ui(key) {
  return (WEB_UI[state.lang] && WEB_UI[state.lang][key]) || WEB_UI.en[key] || key;
}

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("data-")) node.setAttribute(k, v);
    else if (k === "checked") node.checked = Boolean(v);
    else if (k === "disabled") node.disabled = Boolean(v);
    else if (v !== undefined && v !== null) node.setAttribute(k, String(v));
  }
  for (const child of children) {
    if (child !== null && child !== undefined) node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function locEntry(group, entry) {
  if (state.lang !== "de") return entry;
  const cat = state.catalogs.de;
  const tr = cat && cat[group] && cat[group][entry.id];
  if (!tr) return entry;
  return { ...entry, ...tr };
}

function locRisk(risk) {
  const low = String(risk || "low").toLowerCase();
  if (state.lang === "de" && state.catalogs.de && state.catalogs.de.risk_levels) {
    return state.catalogs.de.risk_levels[low] || low.toUpperCase();
  }
  return low.toUpperCase();
}

function riskPillClass(risk) {
  const low = String(risk || "low").toLowerCase();
  if (low === "critical" || low === "high") return "pill pill-danger";
  if (low === "medium") return "pill pill-warn";
  return "pill pill-ok";
}

async function apiFetch(url, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (options.method === "POST") {
    headers["Content-Type"] = "application/json";
    if (state.csrf) headers["X-CSRF-Token"] = state.csrf;
  }
  const resp = await fetch(url, { ...options, headers, credentials: "same-origin" });
  const data = await resp.json().catch(() => ({}));
  return { ok: resp.ok, status: resp.status, data, headers: resp.headers };
}

function updateValidPill() {
  const vp = document.getElementById("valid-pill");
  if (!state.plan || !state.plan.validation) {
    vp.textContent = "—";
    vp.className = "pill pill-muted";
    return;
  }
  const valid = Boolean(state.plan.validation.valid);
  vp.textContent = valid ? ui("valid_ok") : ui("valid_err");
  vp.className = valid ? "pill pill-ok" : "pill pill-danger";
}

function locList(kind, rawList) {
  if (state.lang === "de" && state.plan && state.plan.localized && Array.isArray(state.plan.localized[kind]) && state.plan.localized[kind].length === rawList.length) {
    return state.plan.localized[kind];
  }
  return rawList;
}

function setLang(lang) {
  if (lang !== "en" && lang !== "de") return;
  state.lang = lang;
  document.documentElement.lang = lang;
  document.querySelectorAll("[data-lang]").forEach((btn) => {
    btn.classList.toggle("active", btn.getAttribute("data-lang") === lang);
  });
  applyStaticLabels();
  if (state.schema) {
    if (lang === "de" && (!state.plan || !state.plan.localized)) {
      renderAll();
      refreshPlan(true);
    } else {
      renderAll();
    }
  }
}

function applyStaticLabels() {
  document.getElementById("login-subtitle").textContent = state.applyEnabled ? ui("login_subtitle_apply") : ui("login_subtitle");
  const loginPill = document.getElementById("login-mode-pill");
  if (loginPill) {
    loginPill.textContent = state.applyEnabled ? ui("mode_apply_pill") : ui("mode_pill");
    loginPill.className = state.applyEnabled ? "pill pill-warn" : "pill pill-info";
  }
  document.getElementById("login-label").textContent = ui("login_label");
  document.getElementById("token-input").setAttribute("placeholder", ui("login_placeholder"));
  document.getElementById("login-hint").textContent = ui("login_hint");
  document.getElementById("login-submit").textContent = ui("login_submit");
  const loginErr = document.getElementById("login-error");
  if (loginErr && state.loginError) {
    loginErr.textContent = ui("login_invalid");
    loginErr.classList.remove("hidden");
  }
  document.getElementById("nav-dashboard").textContent = ui("nav_dashboard");
  document.getElementById("nav-wizard").textContent = ui("nav_wizard");
  document.getElementById("nav-plan").textContent = ui("nav_plan");
  document.getElementById("nav-export").textContent = ui("nav_export");
  document.getElementById("logout-btn").textContent = ui("logout");
  const modePill = document.getElementById("mode-pill");
  modePill.textContent = state.applyEnabled ? ui("mode_apply_pill") : ui("mode_pill");
  modePill.className = state.applyEnabled ? "pill pill-warn" : "pill pill-info";
  document.getElementById("apply-panel-heading").textContent = ui("apply_panel_heading");
  const applyBadge = document.getElementById("apply-mode-badge");
  applyBadge.textContent = state.applyEnabled ? ui("apply_badge_on") : ui("apply_badge_off");
  applyBadge.className = state.applyEnabled ? "pill pill-warn" : "pill pill-info";
  document.getElementById("apply-disabled-hint").textContent = ui("apply_disabled_hint");
  document.getElementById("apply-disabled-hint").classList.toggle("hidden", state.applyEnabled);
  document.getElementById("apply-controls").classList.toggle("hidden", !state.applyEnabled);
  document.getElementById("apply-step1-heading").textContent = ui("apply_step1_heading");
  document.getElementById("apply-step1-desc").textContent = ui("apply_step1_desc");
  document.getElementById("prepare-apply-btn").textContent = ui("prepare_apply_btn");
  document.getElementById("apply-overwrite-lbl").textContent = ui("apply_overwrite_lbl");
  const svBadge = document.getElementById("schema-version-badge");
  if (svBadge && state.schema && state.schema.schema_version) {
    svBadge.textContent = `v${state.schema.schema_version} schema`;
  }
  document.getElementById("apply-risk-lbl").textContent = ui("apply_risk_lbl");
  document.getElementById("apply-confirm-lbl").textContent = ui("apply_confirm_lbl");
  document.getElementById("execute-apply-btn").textContent = ui("execute_apply_btn");
  document.getElementById("start-step2-heading").textContent = ui("start_step2_heading");
  document.getElementById("start-step2-desc").textContent = ui("start_step2_desc");
  document.getElementById("prepare-start-btn").textContent = ui("prepare_start_btn");
  document.getElementById("start-confirm-lbl").textContent = ui("start_confirm_lbl");
  document.getElementById("execute-start-btn").textContent = ui("execute_start_btn");
  document.getElementById("bootstrap-panel-heading").textContent = ui("bootstrap_heading");
  const bsBadge = document.getElementById("bootstrap-mode-badge");
  bsBadge.textContent = state.applyEnabled ? ui("bootstrap_badge_on") : ui("bootstrap_badge_off");
  bsBadge.className = state.applyEnabled ? "pill pill-warn" : "pill pill-info";
  document.getElementById("bootstrap-panel-desc").textContent = ui("bootstrap_desc");
  document.getElementById("bootstrap-discover-lbl").textContent = ui("bootstrap_discover_lbl");
  document.getElementById("bootstrap-preset-lbl").textContent = ui("bootstrap_preset_lbl");
  document.getElementById("bootstrap-preset-opt-none").textContent = ui("bootstrap_preset_none");
  document.getElementById("bootstrap-preset-opt-conservative").textContent = ui("bootstrap_preset_conservative");
  document.getElementById("bootstrap-preset-desc").textContent = ui("bootstrap_preset_desc");
  document.getElementById("bootstrap-preset-lang-lbl").textContent = ui("bootstrap_preset_lang_lbl");
  document.getElementById("bootstrap-preset-lang-opt-en").textContent = ui("bootstrap_preset_lang_en");
  document.getElementById("bootstrap-preset-lang-opt-de").textContent = ui("bootstrap_preset_lang_de");
  document.getElementById("bootstrap-extras-heading").textContent = ui("bootstrap_extras_heading");
  document.getElementById("bootstrap-jf-naming-lbl").textContent = ui("bootstrap_jf_naming_lbl");
  document.getElementById("bootstrap-delay-lbl").textContent = ui("bootstrap_delay_lbl");
  document.getElementById("bootstrap-delay-desc").textContent = ui("bootstrap_delay_desc");
  document.getElementById("bootstrap-delay-bypass-lbl").textContent = ui("bootstrap_delay_bypass_lbl");
  document.getElementById("bootstrap-delay-bypass-desc").textContent = ui("bootstrap_delay_bypass_desc");
  document.getElementById("bootstrap-jf-realtime-lbl").textContent = ui("bootstrap_jf_realtime_lbl");
  document.getElementById("bootstrap-sab-host-lbl").textContent = ui("bootstrap_sab_host_lbl");
  document.getElementById("bootstrap-sab-low-impact-lbl").textContent = ui("bootstrap_sab_low_impact_lbl");
  document.getElementById("bootstrap-sab-safety-lbl").textContent = ui("bootstrap_sab_safety_lbl");
  document.getElementById("bootstrap-prowlarr-anime-lbl").textContent = ui("bootstrap_prowlarr_anime_lbl");
  document.getElementById("bootstrap-bazarr-link-lbl").textContent = ui("bootstrap_bazarr_link_lbl");
  document.getElementById("bootstrap-bazarr-defaults-lbl").textContent = ui("bootstrap_bazarr_defaults_lbl");
  document.getElementById("bootstrap-arr-unmonitor-lbl").textContent = ui("bootstrap_arr_unmonitor_lbl");
  document.getElementById("bootstrap-arr-empty-dirs-lbl").textContent = ui("bootstrap_arr_empty_dirs_lbl");
  document.getElementById("bootstrap-arr-remove-completed-lbl").textContent = ui("bootstrap_arr_remove_completed_lbl");
  document.getElementById("bootstrap-arr-remove-failed-lbl").textContent = ui("bootstrap_arr_remove_failed_lbl");
  document.getElementById("preview-bootstrap-btn").textContent = ui("preview_bootstrap_btn");
  document.getElementById("bootstrap-confirm-lbl").textContent = ui("bootstrap_confirm_lbl");
  document.getElementById("execute-bootstrap-btn").textContent = ui("execute_bootstrap_btn");
  syncBootstrapDelayUi();
  document.getElementById("dash-prereq-heading").textContent = ui("dash_prereq");
  document.getElementById("dash-selected-heading").textContent = ui("dash_selected");
  document.getElementById("dash-roadmap-heading").textContent = ui("dash_roadmap");
  document.getElementById("wizard-prev").textContent = ui("back");
  document.getElementById("wizard-next").textContent = ui("next");
  document.getElementById("plan-cmd-heading").textContent = ui("plan_cmd");
  document.getElementById("copy-cmd-btn").textContent = ui("copy");
  document.getElementById("plan-overrides-heading").textContent = ui("plan_overrides");
  document.getElementById("plan-steps-heading").textContent = ui("plan_steps");
  document.getElementById("export-cfg-heading").textContent = ui("export_cfg");
  document.getElementById("export-cfg-desc").textContent = ui("export_cfg_desc");
  document.getElementById("download-config-btn").textContent = ui("export_cfg_btn");
  document.getElementById("export-plan-heading").textContent = ui("export_plan");
  document.getElementById("export-plan-desc").textContent = ui("export_plan_desc");
  document.getElementById("download-plan-btn").textContent = ui("export_plan_btn");
  document.getElementById("export-note-heading").textContent = ui("export_note");
  const vt = {
    dashboard: ["title_dashboard", "sub_dashboard"],
    wizard: ["title_wizard", "sub_wizard"],
    plan: ["title_plan", "sub_plan"],
    export: ["title_export", "sub_export"],
  }[state.view];
  document.getElementById("view-title").textContent = ui(vt[0]);
  document.getElementById("view-subtitle").textContent = ui(vt[1]);
  updateValidPill();
}

function showView(name) {
  state.view = name;
  document.querySelectorAll(".view").forEach((s) => s.classList.add("hidden"));
  document.getElementById(`view-${name}`).classList.remove("hidden");
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.getAttribute("data-view") === name));
  applyStaticLabels();
}

async function refreshPlan(preserveUiState = false) {
  const errBox = document.getElementById("global-alert");
  const prevSha = state.plan ? state.plan.plan_sha256 : "";
  const res = await apiFetch("/api/plan", {
    method: "POST",
    body: JSON.stringify({ config: state.config, lang: state.lang }),
  });
  if (res.status === 401) {
    showLogin();
    return;
  }
  if (!res.ok) {
    errBox.textContent = res.data.error || "Request failed";
    errBox.classList.remove("hidden");
    return;
  }
  errBox.classList.add("hidden");
  state.plan = res.data;
  if (!(preserveUiState && prevSha && res.data.plan_sha256 === prevSha)) {
    state.startReadiness = null;
    resetPendingNonces();
  }
  updateValidPill();
  renderDashboard();
  renderPlan();
  renderWizardValidation();
  renderStoredBanners();
}

function resetPendingNonces() {
  state.applyNonce = "";
  state.applyPlanSha = "";
  state.startNonce = "";
  state.startPlanSha = "";
  state.bootstrapNonce = "";
  state.bootstrapPlanSha = "";
  document.getElementById("apply-confirm-box").classList.add("hidden");
  document.getElementById("start-confirm-box").classList.add("hidden");
  document.getElementById("bootstrap-confirm-box").classList.add("hidden");
  document.getElementById("apply-confirm-cb").checked = false;
  document.getElementById("apply-overwrite-cb").checked = false;
  document.getElementById("apply-risk-input").value = "";
  document.getElementById("start-confirm-cb").checked = false;
  document.getElementById("bootstrap-confirm-cb").checked = false;
  const curSha = state.plan ? state.plan.plan_sha256 : "";
  document.getElementById("prepare-start-btn").disabled = !(state.applyEnabled && state.appliedPlanSha && curSha === state.appliedPlanSha);
}

function showResultBox(id, kind, text, hint) {
  const box = document.getElementById(id);
  clear(box);
  box.className = `alert alert-${kind}`;
  box.appendChild(document.createTextNode(text));
  if (hint) {
    box.appendChild(el("div", { class: "tiny", text: hint }));
  }
  box.classList.remove("hidden");
}

function renderDashboard() {
  const st = state.status;
  const host = st.host;
  const stats = document.getElementById("dashboard-stats");
  clear(stats);

  const ram = host.mem_total_mib ? `${host.mem_total_mib} MiB` : ui("unknown");
  const free = host.root_free_gib !== null && host.root_free_gib !== undefined ? `${host.root_free_gib} GiB ${ui("free_on_root")}` : ui("unknown");
  const dockerTxt = host.docker_available && host.docker_compose_available ? ui("available") : ui("missing");
  const envTxt = st.env_status.exists ? ui("present") : ui("absent");

  const cards = [
    [ui("stat_host"), `${host.os} ${host.machine}`, `Python ${host.python}`],
    [ui("stat_resources"), `${host.cpu_count || ui("unknown")} CPU / ${ram}`, `${free} • ${ui("tier_label")}: ${host.recommended_tier}`],
    [ui("stat_docker"), dockerTxt, `GPU: ${host.suggested_gpu_overlay}`],
    [ui("stat_env"), envTxt, `${st.env_status.configured_secret_count} ${ui("secrets_preserved")}`],
  ];
  for (const [label, value, sub] of cards) {
    stats.appendChild(el("div", { class: "stat-card" }, [
      el("div", { class: "stat-label", text: label }),
      el("div", { class: "stat-value", text: value }),
      el("div", { class: "stat-sub", text: sub }),
    ]));
  }

  const plist = document.getElementById("prereq-list");
  clear(plist);
  const deChecks = (state.catalogs.de && state.catalogs.de.prereq_checks) || {};
  for (const chk of st.checks) {
    const tr = state.lang === "de" ? deChecks[chk.id] : null;
    const title = tr ? tr.title : chk.title;
    let detail = chk.detail;
    if (tr) {
      const tpl = tr[`detail_${chk.status}`] || tr.detail_ok || chk.detail;
      detail = tpl.replace("{os}", host.os).replace("{machine}", host.machine).replace("{python}", host.python);
    }
    const cls = chk.status === "ok" ? "pill pill-ok" : chk.status === "warn" ? "pill pill-warn" : chk.status === "missing" ? "pill pill-danger" : "pill pill-muted";
    plist.appendChild(el("div", { class: "prereq-item" }, [
      el("div", { class: "prereq-top" }, [
        el("strong", { text: title }),
        el("span", { class: cls, text: chk.status.toUpperCase() }),
      ]),
      el("div", { class: "prereq-detail", text: stripTicks(detail) }),
    ]));
  }

  const sel = document.getElementById("selected-summary");
  clear(sel);
  const profs = state.config.profiles.length ? state.config.profiles.join(", ") : ui("none_jf");
  const ovs = state.config.overlays.length ? state.config.overlays.join(", ") : ui("none");
  sel.appendChild(el("p", {}, [el("strong", { text: `${ui("profiles_label")}: ` }), profs]));
  sel.appendChild(el("p", {}, [el("strong", { text: `${ui("overlays_label")}: ` }), ovs]));
  if (state.plan) {
    sel.appendChild(el("pre", { class: "code-box", text: state.plan.compose_command }));
  }

  const rlist = document.getElementById("roadmap-list");
  clear(rlist);
  for (const item of st.roadmap || []) {
    rlist.appendChild(el("li", { text: stripTicks(item[state.lang] || item.en) }));
  }
}

function renderWizardValidation() {
  const banner = document.getElementById("wizard-validation-banner");
  clear(banner);
  if (!state.plan || !state.plan.validation) {
    banner.classList.add("hidden");
    return;
  }
  const errors = locList("errors", state.plan.validation.errors).map(stripTicks);
  const warnings = locList("warnings", state.plan.validation.warnings).map(stripTicks);
  if (!errors.length && !warnings.length) {
    banner.classList.add("hidden");
    return;
  }
  banner.classList.remove("hidden");
  if (errors.length) {
    banner.appendChild(el("div", { class: "alert alert-error" }, [
      el("strong", { text: `${ui("plan_errors")}: ` }),
      errors.join(" | "),
    ]));
  }
  if (warnings.length) {
    banner.appendChild(el("div", { class: "alert alert-warn" }, [
      el("strong", { text: `${ui("plan_warnings")}: ` }),
      warnings.join(" | "),
    ]));
  }
}

function renderWizard() {
  const stepsEl = document.getElementById("wizard-steps");
  clear(stepsEl);
  const labels = [ui("step_base"), ui("step_profiles"), ui("step_overlays"), ui("step_options"), ui("step_summary")];
  labels.forEach((lbl, idx) => {
    const chip = el("button", { type: "button", class: `step-chip${idx === state.wizardStep ? " active" : ""}`, text: lbl });
    chip.addEventListener("click", () => { state.wizardStep = idx; renderWizard(); });
    stepsEl.appendChild(chip);
  });

  const body = document.getElementById("wizard-body");
  clear(body);
  const schema = state.schema;

  if (state.wizardStep === 0) {
    const grid = el("div", { class: "form-grid" });
    for (const f of schema.base_fields) {
      const loc = locEntry("base_fields", f);
      const wrap = el("div");
      wrap.appendChild(el("label", { text: loc.title }));
      if (f.type === "bool") {
        const cb = el("input", { type: "checkbox", checked: Boolean(state.config.base[f.id]) });
        cb.addEventListener("change", () => { state.config.base[f.id] = cb.checked; refreshPlan(); });
        wrap.appendChild(el("label", { class: "option-toggle" }, [cb, stripTicks(loc.description)]));
      } else if (f.type === "enum") {
        const sel = el("select");
        for (const ch of f.choices) {
          const opt = el("option", { value: ch, text: ch });
          if (state.config.base[f.id] === ch) opt.selected = true;
          sel.appendChild(opt);
        }
        sel.addEventListener("change", () => { state.config.base[f.id] = sel.value; refreshPlan(); });
        wrap.appendChild(sel);
        wrap.appendChild(el("p", { class: "option-meta", text: stripTicks(loc.description) }));
      } else {
        const inp = el("input", { type: "text", value: String(state.config.base[f.id] ?? "") });
        inp.addEventListener("change", () => { state.config.base[f.id] = inp.value; refreshPlan(); });
        wrap.appendChild(inp);
        wrap.appendChild(el("p", { class: "option-meta", text: stripTicks(loc.description) }));
      }
      grid.appendChild(wrap);
    }
    body.appendChild(grid);
  } else if (state.wizardStep === 1 || state.wizardStep === 2) {
    const isProfiles = state.wizardStep === 1;
    const group = isProfiles ? "profiles" : "overlays";
    const list = el("div", { class: "option-list" });
    for (const entry of schema[group]) {
      const loc = locEntry(group, entry);
      const active = state.config[group].includes(entry.id);
      const cb = el("input", { type: "checkbox", checked: active });
      cb.addEventListener("change", () => {
        const set = new Set(state.config[group]);
        if (cb.checked) set.add(entry.id); else set.delete(entry.id);
        state.config[group] = Array.from(set);
        renderWizard();
        refreshPlan();
      });
      list.appendChild(el("div", { class: `option-card${active ? " selected" : ""}` }, [
        el("div", { class: "option-head" }, [
          el("label", { class: "option-toggle" }, [cb, loc.title]),
          el("span", { class: riskPillClass(entry.risk_level), text: `${ui("risk_lbl")}: ${locRisk(entry.risk_level)}` }),
        ]),
        el("p", { class: "option-meta", text: `${ui("purpose")}: ${stripTicks(loc.description)}` }),
        entry.prerequisites && entry.prerequisites.length
          ? el("p", { class: "option-meta", text: `${ui("prereqs")}: ${(loc.prerequisites || []).map(stripTicks).join("; ")}` })
          : null,
        el("p", { class: "option-meta", text: `${ui("impact")}: ${stripTicks(loc.impact)} (${ui("default_lbl")}: ${JSON.stringify(entry.default)})` }),
      ]));
    }
    body.appendChild(list);
  } else if (state.wizardStep === 3) {
    for (const cat of schema.categories) {
      const opts = schema.options.filter((o) => o.category === cat.id);
      if (!opts.length) continue;
      const locCat = locEntry("categories", cat);
      body.appendChild(el("h4", { class: "cat-heading", text: `${locCat.title} — ${stripTicks(locCat.description)}` }));
      const list = el("div", { class: "option-list" });
      for (const opt of opts) {
        const loc = locEntry("options", opt);
        const cur = state.config.options[opt.id];
        let control;
        if (opt.type === "bool") {
          const cb = el("input", { type: "checkbox", checked: Boolean(cur) });
          cb.addEventListener("change", () => { state.config.options[opt.id] = cb.checked; renderWizard(); refreshPlan(); });
          control = el("label", { class: "option-toggle" }, [cb, loc.title]);
        } else if (opt.type === "enum") {
          const sel = el("select", { class: "option-control" });
          for (const ch of opt.choices) {
            const o = el("option", { value: ch, text: ch });
            if (cur === ch) o.selected = true;
            sel.appendChild(o);
          }
          sel.addEventListener("change", () => { state.config.options[opt.id] = sel.value; refreshPlan(); });
          control = el("div", {}, [el("strong", { text: loc.title }), sel]);
        } else if (opt.type === "string" || opt.type === "path") {
          const inp = el("input", { type: "text", class: "option-control", value: String(cur ?? "") });
          inp.addEventListener("change", () => { state.config.options[opt.id] = inp.value; refreshPlan(); });
          control = el("div", {}, [el("strong", { text: loc.title }), inp]);
        } else {
          const inp = el("input", { type: "number", class: "option-control", value: String(cur), min: opt.min, max: opt.max, step: opt.type === "float" ? "0.5" : "1" });
          inp.addEventListener("change", () => {
            const parsed = opt.type === "float" ? parseFloat(inp.value) : parseInt(inp.value, 10);
            if (!Number.isNaN(parsed)) { state.config.options[opt.id] = parsed; refreshPlan(); }
          });
          control = el("div", {}, [el("strong", { text: loc.title }), inp]);
        }
        list.appendChild(el("div", { class: `option-card${opt.type === "bool" && cur !== opt.default ? " selected" : ""}` }, [
          el("div", { class: "option-head" }, [
            control,
            el("span", { class: riskPillClass(opt.risk_level), text: `${ui("risk_lbl")}: ${locRisk(opt.risk_level)}` }),
          ]),
          el("p", { class: "option-meta", text: `${ui("purpose")}: ${stripTicks(loc.description)}` }),
          loc.prerequisites && loc.prerequisites.length
            ? el("p", { class: "option-meta", text: `${ui("prereqs")}: ${loc.prerequisites.map(stripTicks).join("; ")}` })
            : null,
          el("p", { class: "option-meta", text: `${ui("impact")}: ${stripTicks(loc.impact)} (${ui("default_lbl")}: ${JSON.stringify(opt.default)})` }),
        ]));
      }
      body.appendChild(list);
    }
  } else {
    body.appendChild(el("pre", { class: "code-box", text: state.plan ? state.plan.compose_command : "" }));
    body.appendChild(el("button", { type: "button", class: "btn btn-primary", text: ui("nav_plan") }));
    body.lastChild.addEventListener("click", () => showView("plan"));
  }

  document.getElementById("wizard-prev").disabled = state.wizardStep === 0;
  document.getElementById("wizard-next").disabled = state.wizardStep === labels.length - 1;
  renderWizardValidation();
}

function renderPlan() {
  if (!state.plan) return;
  document.getElementById("plan-compose-cmd").textContent = state.plan.compose_command;

  const issues = document.getElementById("plan-issues");
  clear(issues);
  const errors = locList("errors", state.plan.validation.errors).map(stripTicks);
  const warnings = locList("warnings", state.plan.validation.warnings).map(stripTicks);
  const confs = state.plan.validation.requires_confirmations;
  const confReasons = locList("confirmation_reasons", confs.map((c) => c.reason)).map(stripTicks);
  if (errors.length) {
    issues.appendChild(el("div", { class: "alert alert-error" }, [
      el("strong", { text: `${ui("plan_errors")}: ` }),
      el("ul", {}, errors.map((e) => el("li", { text: e }))),
    ]));
  }
  if (warnings.length) {
    issues.appendChild(el("div", { class: "alert alert-warn" }, [
      el("strong", { text: `${ui("plan_warnings")}: ` }),
      el("ul", {}, warnings.map((w) => el("li", { text: w }))),
    ]));
  }
  if (confs.length) {
    issues.appendChild(el("div", { class: "alert alert-warn" }, [
      el("strong", { text: `${ui("plan_confirmations")}: ` }),
      el("ul", {}, confs.map((c, idx) => el("li", { text: `[${locRisk(c.risk_level)}] ${c.id}: ${confReasons[idx]}` }))),
    ]));
  }

  const ovBox = document.getElementById("plan-overrides-table");
  clear(ovBox);
  const entries = Object.entries(state.plan.env_changes_vs_example || {});
  if (!entries.length) {
    ovBox.appendChild(el("p", { class: "muted", text: ui("plan_no_changes") }));
  } else {
    const tbody = el("tbody");
    for (const [k, v] of entries) {
      tbody.appendChild(el("tr", {}, [el("td", {}, [el("code", { text: k })]), el("td", { text: String(v) })]));
    }
    ovBox.appendChild(el("table", {}, [
      el("thead", {}, [el("tr", {}, [el("th", { text: ui("col_key") }), el("th", { text: ui("col_value") })])]),
      tbody,
    ]));
  }

  const sl = document.getElementById("plan-steps-list");
  clear(sl);
  for (const s of locList("manual_next_steps", state.plan.manual_next_steps || [])) {
    sl.appendChild(el("li", { text: stripTicks(s) }));
  }
}

function renderStoredBanners() {
  if (state.applyResult) {
    const r = state.applyResult;
    const text = r.ok ? ui("apply_ok").replace("{hash}", r.hash.slice(0, 12)) : ui("apply_err_prefix").replace("{err}", r.err);
    showResultBox("apply-result", r.ok ? "ok" : "error", text, stripTicks(r.hint || ""));
    if (r.ok && Array.isArray(r.actions) && r.actions.length) {
      const box = document.getElementById("apply-result");
      box.appendChild(el("div", { class: "tiny", text: ui("apply_actions_lbl") }));
      box.appendChild(el("ul", { class: "tiny" }, r.actions.map((a) => el("li", { text: stripTicks(a) }))));
    }
  }
  if (state.startReadiness) {
    const sr = state.startReadiness;
    const det = document.getElementById("start-readiness-details");
    clear(det);
    if (!sr.ready) {
      det.appendChild(el("strong", { text: ui("start_blocked") }));
      det.appendChild(el("ul", {}, pickI18nList(sr.blockersI18n, sr.blockers).map((b) => el("li", { text: stripTicks(b) }))));
      document.getElementById("start-confirm-wrap").classList.add("hidden");
      document.getElementById("execute-start-btn").classList.add("hidden");
    } else {
      det.appendChild(el("div", { class: "alert alert-ok", text: ui("start_ready") }));
      const warnItems = pickI18nList(sr.warningsI18n, sr.warnings);
      if (warnItems.length) {
        det.appendChild(el("ul", {}, warnItems.map((w) => el("li", { text: stripTicks(w) }))));
      }
      document.getElementById("start-confirm-wrap").classList.remove("hidden");
      document.getElementById("execute-start-btn").classList.remove("hidden");
    }
    document.getElementById("start-confirm-box").classList.remove("hidden");
  }
  if (state.startResult) {
    const r = state.startResult;
    const text = r.ok ? ui("start_ok").replace("{cmd}", r.cmd) : ui("start_err_prefix").replace("{err}", r.err);
    showResultBox("start-result", r.ok ? "ok" : "error", text, stripTicks(r.hint || ""));
  }
  if (state.exportStatus) {
    const es = state.exportStatus;
    const statusEl = document.getElementById("export-status");
    statusEl.textContent = ui("export_prepared").replace("{file}", es.file).replace("{bytes}", String(es.bytes));
    statusEl.classList.remove("hidden");
  }
  if (state.bootstrapError) {
    const be = state.bootstrapError;
    showResultBox("bootstrap-result", "error", ui("bootstrap_err_prefix").replace("{err}", be.err), stripTicks(be.hint || ""));
  }
}

function renderBootstrapReport(data, isApplyResult) {
  const sumEl = document.getElementById("bootstrap-summary");
  const warnEl = document.getElementById("bootstrap-warnings");
  const tblWrap = document.getElementById("bootstrap-table-wrap");
  const stepsWrap = document.getElementById("bootstrap-next-steps");
  clear(sumEl);
  clear(warnEl);
  clear(tblWrap);
  clear(stepsWrap);
  if (!data || !data.summary) {
    sumEl.classList.add("hidden");
    warnEl.classList.add("hidden");
    tblWrap.classList.add("hidden");
    stepsWrap.classList.add("hidden");
    return;
  }
  const s = data.summary;
  const warnCnt = Number(s.warnings !== undefined ? s.warnings : (data.warnings || []).length);
  const pills = [
    ["exists", "pill-ok", s.exists || 0],
    ["planned", "pill-info", s.planned || 0],
    ["created", "pill-ok", s.created || 0],
    ["updated", "pill-ok", s.updated || 0],
    ["missing_key", "pill-warn", s.missing_key || 0],
    ["skipped_customized", "pill-info", s.skipped_customized || 0],
    ["skipped_unsupported_version", "pill-warn", s.skipped_unsupported_version || 0],
    ["skipped", "pill-muted", s.skipped || 0],
    ["manual_step_required", "pill-info", s.manual_step_required || 0],
    ["warnings", "pill-warn", warnCnt],
    ["error", "pill-danger", s.error || 0],
  ];
  for (const [key, cls, cnt] of pills) {
    if (cnt > 0 || key === "planned" || key === "exists") {
      sumEl.appendChild(el("span", { class: `pill ${cls}`, text: `${ui(`bs_${key}`)}: ${cnt}` }));
    }
  }
  sumEl.classList.remove("hidden");

  const warnItems = pickI18nList(data.warnings_i18n, data.warnings);
  if (warnItems.length) {
    warnEl.appendChild(el("strong", { text: ui("bootstrap_warnings_lbl") }));
    warnEl.appendChild(el("ul", {}, warnItems.map((w) => el("li", { text: stripTicks(w) }))));
    warnEl.classList.remove("hidden");
  } else {
    warnEl.classList.add("hidden");
  }

  const statusClass = (u) => {
    if (u === "exists" || u === "created" || u === "updated") return "pill pill-ok";
    if (u === "planned" || u === "manual_step_required" || u === "skipped_customized") return "pill pill-info";
    if (u === "missing_key" || u === "skipped_unsupported_version") return "pill pill-warn";
    if (u === "error") return "pill pill-danger";
    return "pill pill-muted";
  };

  const tbody = el("tbody");
  const actionErrorDetails = new Set();
  for (const act of data.actions || []) {
    const u = act.ui_status || act.status;
    const enDet = String((act.detail_i18n && act.detail_i18n.en) || act.detail || "").trim().toLowerCase();
    if (u === "error" && enDet) actionErrorDetails.add(enDet);
    const detTxt = act.detail_i18n ? stripTicks(pickI18n(act.detail_i18n, act.detail)) : locDetail(act.detail);
    const hintTxt = stripTicks(pickI18n(act.hint_i18n, act.hint));
    const msg = [detTxt, hintTxt].filter(Boolean).join(" — ");
    tbody.appendChild(el("tr", {}, [
      el("td", { text: act.service || "" }),
      el("td", { text: locKind(act.kind) }),
      el("td", { text: act.target || "" }),
      el("td", {}, [el("span", { class: statusClass(u), text: ui(`bs_${u}`) || String(u).toUpperCase() })]),
      el("td", { text: msg }),
    ]));
  }
  for (const err of data.errors || []) {
    const enMsg = String((err.message_i18n && err.message_i18n.en) || err.message || "").trim().toLowerCase();
    // Deduplicate top-level errors already shown inside an action error row
    if (Array.from(actionErrorDetails).some((d) => d && (enMsg.includes(d) || d.includes(enMsg)))) continue;
    const msgTxt = err.message_i18n ? stripTicks(pickI18n(err.message_i18n, err.message)) : locDetail(err.message);
    const hintTxt = stripTicks(pickI18n(err.hint_i18n, err.hint));
    const msg = [msgTxt, hintTxt].filter(Boolean).join(" — ");
    tbody.appendChild(el("tr", {}, [
      el("td", { text: "—" }),
      el("td", { text: locKind("error") }),
      el("td", { text: "—" }),
      el("td", {}, [el("span", { class: "pill pill-danger", text: ui("bs_error") })]),
      el("td", { text: msg }),
    ]));
  }
  tblWrap.appendChild(el("table", {}, [
    el("thead", {}, [el("tr", {}, [
      el("th", { text: ui("col_service") }),
      el("th", { text: ui("col_kind") }),
      el("th", { text: ui("col_target") }),
      el("th", { text: ui("col_status") }),
      el("th", { text: ui("col_detail") }),
    ])]),
    tbody,
  ]));
  tblWrap.classList.remove("hidden");

  const notes = pickI18nList(data.next_steps_i18n, data.next_steps);
  if (notes.length) {
    stepsWrap.appendChild(el("strong", { class: "tiny", text: ui("bootstrap_next_steps_lbl") }));
    stepsWrap.appendChild(el("ul", { class: "roadmap-list" }, notes.map((n) => el("li", { text: stripTicks(n) }))));
    stepsWrap.classList.remove("hidden");
  } else {
    stepsWrap.classList.add("hidden");
  }

  const hasIssues = (s.error || 0) > 0 || warnCnt > 0;
  const fmt = (tpl) => tpl
    .replace("{planned}", String(s.planned || 0))
    .replace("{exists}", String(s.exists || 0))
    .replace("{created}", String(s.created || 0))
    .replace("{updated}", String(s.updated || 0))
    .replace("{missing}", String(s.missing_key || 0))
    .replace("{manual}", String(s.manual_step_required || 0))
    .replace("{warn}", String(warnCnt))
    .replace("{err}", String(s.error || 0));
  const bkNote = data.preset_backup_saved ? ui("bootstrap_preset_backup_note") : "";
  if (isApplyResult) {
    if (data.ok && warnCnt === 0) showResultBox("bootstrap-result", "ok", fmt(ui("bootstrap_apply_ok")), bkNote);
    else showResultBox("bootstrap-result", "warn", fmt(ui("bootstrap_apply_partial")), bkNote);
  } else if ((s.planned || 0) > 0) {
    showResultBox("bootstrap-result", hasIssues ? "warn" : "ok", fmt(ui("bootstrap_preview_ok")), "");
  } else {
    showResultBox("bootstrap-result", hasIssues ? "warn" : "ok", fmt(ui("bootstrap_preview_none")), "");
  }
}

function renderAll() {
  applyStaticLabels();
  renderDashboard();
  renderWizard();
  renderPlan();
  renderStoredBanners();
  if (state.bootstrapLastData) renderBootstrapReport(state.bootstrapLastData, Boolean(state.bootstrapLastData.applied));
}

function showLogin() {
  document.getElementById("login-screen").classList.remove("hidden");
  document.getElementById("app-shell").classList.add("hidden");
}

function showApp() {
  document.getElementById("login-screen").classList.add("hidden");
  document.getElementById("app-shell").classList.remove("hidden");
}

async function loadBootstrap() {
  const res = await apiFetch(`/api/bootstrap?lang=${encodeURIComponent(state.lang)}`);
  if (!res.ok) {
    showLogin();
    return false;
  }
  state.schema = res.data.schema;
  state.catalogs = res.data.i18n;
  state.status = res.data.status;
  state.config = res.data.defaults;
  state.applyEnabled = Boolean(res.data.apply_enabled);
  state.savedServerApplyEnabled = state.applyEnabled;
  state.appliedPlanSha = "";
  applyStaticLabels();
  showApp();
  await refreshPlan();
  renderWizard();
  return true;
}

async function downloadExport(kind) {
  const res = await apiFetch("/api/export", {
    method: "POST",
    body: JSON.stringify({ kind, config: state.config }),
  });
  if (!res.ok) {
    const box = document.getElementById("global-alert");
    box.textContent = res.data.error || "Export failed";
    box.classList.remove("hidden");
    return;
  }
  const text = JSON.stringify(res.data, null, 2) + "\n";
  const blob = new Blob([text], { type: "application/json" });
  const filename = kind === "plan" ? "installer-plan.json" : "installer-config.json";
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
  const statusEl = document.getElementById("export-status");
  state.exportStatus = { file: filename, bytes: blob.size };
  statusEl.textContent = ui("export_prepared").replace("{file}", filename).replace("{bytes}", String(blob.size));
  statusEl.classList.remove("hidden");
}

function bindEvents() {
  document.querySelectorAll("[data-lang]").forEach((btn) => {
    btn.addEventListener("click", () => setLang(btn.getAttribute("data-lang")));
  });
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => showView(btn.getAttribute("data-view")));
  });
  document.getElementById("wizard-prev").addEventListener("click", () => {
    if (state.wizardStep > 0) { state.wizardStep -= 1; renderWizard(); }
  });
  document.getElementById("wizard-next").addEventListener("click", () => {
    if (state.wizardStep < 4) { state.wizardStep += 1; renderWizard(); }
  });
  document.getElementById("copy-cmd-btn").addEventListener("click", async () => {
    const cmd = document.getElementById("plan-compose-cmd").textContent;
    if (navigator.clipboard && cmd) {
      await navigator.clipboard.writeText(cmd).catch(() => {});
      const b = document.getElementById("copy-cmd-btn");
      b.textContent = ui("copied");
      setTimeout(() => { b.textContent = ui("copy"); }, 1500);
    }
  });
  document.getElementById("download-config-btn").addEventListener("click", (ev) => withBusyButton(ev.currentTarget, "busy_exporting", () => downloadExport("config")));
  document.getElementById("download-plan-btn").addEventListener("click", (ev) => withBusyButton(ev.currentTarget, "busy_exporting", () => downloadExport("plan")));
  document.getElementById("prepare-apply-btn").addEventListener("click", (ev) => withBusyButton(ev.currentTarget, "busy_preparing", async () => {
    const res = await apiFetch("/api/apply/prepare", {
      method: "POST",
      body: JSON.stringify({ config: state.config }),
    });
    if (!res.ok) {
      state.applyResult = { ok: false, err: res.data.error || `HTTP ${res.status}`, hint: res.data.hint || "" };
      renderStoredBanners();
      return;
    }
    state.applyNonce = res.data.nonce || "";
    state.applyPlanSha = res.data.plan_sha256 || "";
    state.applyResult = null;
    document.getElementById("apply-hash-display").textContent = `plan_sha256: ${state.applyPlanSha}`;
    document.getElementById("apply-overwrite-wrap").classList.toggle("hidden", !res.data.requires_overwrite);
    document.getElementById("apply-risk-wrap").classList.toggle("hidden", !res.data.requires_confirm_risky);
    document.getElementById("apply-confirm-cb").checked = false;
    document.getElementById("apply-overwrite-cb").checked = false;
    document.getElementById("apply-risk-input").value = "";
    document.getElementById("apply-result").classList.add("hidden");
    document.getElementById("apply-confirm-box").classList.remove("hidden");
  }));
  document.getElementById("execute-apply-btn").addEventListener("click", (ev) => withBusyButton(ev.currentTarget, "busy_applying", async () => {
    const res = await apiFetch("/api/apply", {
      method: "POST",
      body: JSON.stringify({
        config: state.config,
        nonce: state.applyNonce,
        plan_sha256: state.applyPlanSha,
        confirm_apply: document.getElementById("apply-confirm-cb").checked,
        allow_overwrite: document.getElementById("apply-overwrite-cb").checked,
        confirm_risky_text: document.getElementById("apply-risk-input").value.trim(),
      }),
    });
    state.applyNonce = "";
    document.getElementById("apply-confirm-box").classList.add("hidden");
    if (!res.ok || !res.data.applied) {
      state.appliedPlanSha = "";
      state.applyResult = { ok: false, err: res.data.error || `HTTP ${res.status}`, hint: res.data.hint || "" };
      document.getElementById("prepare-start-btn").disabled = true;
      renderStoredBanners();
      return;
    }
    state.appliedPlanSha = res.data.plan_sha256 || "";
    state.applyResult = { ok: true, hash: state.appliedPlanSha, actions: res.data.actions_taken || [] };
    document.getElementById("prepare-start-btn").disabled = false;
    renderStoredBanners();
    const stRes = await apiFetch("/api/status");
    if (stRes.ok) { state.status = stRes.data; renderDashboard(); }
  }));
  document.getElementById("prepare-start-btn").addEventListener("click", (ev) => withBusyButton(ev.currentTarget, "busy_preparing", async () => {
    const res = await apiFetch("/api/start/prepare", {
      method: "POST",
      body: JSON.stringify({ config: state.config }),
    });
    if (!res.ok) {
      state.startResult = { ok: false, err: res.data.error || `HTTP ${res.status}`, hint: res.data.hint || "" };
      renderStoredBanners();
      return;
    }
    if (!res.data.ready) {
      state.startNonce = "";
      state.startReadiness = {
        ready: false,
        blockers: res.data.blockers || [],
        blockersI18n: res.data.blockers_i18n || null,
        warnings: [],
        warningsI18n: null,
      };
    } else {
      state.startNonce = res.data.nonce || "";
      state.startPlanSha = res.data.plan_sha256 || "";
      state.startReadiness = {
        ready: true,
        blockers: [],
        blockersI18n: null,
        warnings: res.data.warnings || [],
        warningsI18n: res.data.warnings_i18n || null,
      };
    }
    state.startResult = null;
    document.getElementById("start-confirm-cb").checked = false;
    document.getElementById("start-result").classList.add("hidden");
    renderStoredBanners();
  }));
  document.getElementById("execute-start-btn").addEventListener("click", (ev) => withBusyButton(ev.currentTarget, "busy_starting", async () => {
    const res = await apiFetch("/api/start", {
      method: "POST",
      body: JSON.stringify({
        config: state.config,
        nonce: state.startNonce,
        plan_sha256: state.startPlanSha,
        confirm_start: document.getElementById("start-confirm-cb").checked,
      }),
    });
    state.startNonce = "";
    state.startReadiness = null;
    document.getElementById("start-confirm-box").classList.add("hidden");
    if (!res.ok || !res.data.started) {
      state.startResult = { ok: false, err: res.data.error || res.data.reason || `HTTP ${res.status}`, hint: res.data.hint || "" };
      renderStoredBanners();
      return;
    }
    state.startResult = { ok: true, cmd: res.data.compose_command_display || "" };
    renderStoredBanners();
  }));
  const resetBootstrapNonce = () => {
    state.bootstrapNonce = "";
    state.bootstrapPlanSha = "";
    document.getElementById("bootstrap-confirm-box").classList.add("hidden");
    document.getElementById("bootstrap-confirm-cb").checked = false;
  };
  document.getElementById("bootstrap-discover-cb").addEventListener("change", resetBootstrapNonce);
  document.getElementById("bootstrap-preset-select").addEventListener("change", (ev) => {
    document.getElementById("bootstrap-preset-lang-wrap").classList.toggle("hidden", ev.currentTarget.value === "none");
    resetBootstrapNonce();
  });
  document.getElementById("bootstrap-preset-lang-select").addEventListener("change", resetBootstrapNonce);
  for (const elId of [
    "bootstrap-jf-naming-cb",
    "bootstrap-jf-realtime-cb",
    "bootstrap-sab-host-cb",
    "bootstrap-sab-low-impact-cb",
    "bootstrap-sab-safety-cb",
    "bootstrap-prowlarr-anime-cb",
    "bootstrap-bazarr-link-cb",
    "bootstrap-bazarr-defaults-cb",
    "bootstrap-arr-unmonitor-cb",
    "bootstrap-arr-empty-dirs-cb",
    "bootstrap-arr-remove-completed-cb",
    "bootstrap-arr-remove-failed-cb",
  ]) {
    document.getElementById(elId).addEventListener("change", resetBootstrapNonce);
  }
  const onDelayMutate = () => {
    resetBootstrapNonce();
    syncBootstrapDelayUi();
  };
  document.getElementById("bootstrap-delay-input").addEventListener("input", onDelayMutate);
  document.getElementById("bootstrap-delay-input").addEventListener("change", onDelayMutate);
  document.getElementById("bootstrap-delay-bypass-input").addEventListener("input", onDelayMutate);
  document.getElementById("bootstrap-delay-bypass-input").addEventListener("change", onDelayMutate);
  const readBootstrapExtras = () => {
    const delayCheck = syncBootstrapDelayUi();
    if (!delayCheck.valid) return null;
    return {
      enable_jellyfin_realtime_monitor: document.getElementById("bootstrap-jf-realtime-cb").checked,
      jellyfin_id_naming: document.getElementById("bootstrap-jf-naming-cb").checked,
      delay_minutes: delayCheck.value,
      delay_bypass_cf_score: delayCheck.bypassValue,
      sab_allow_internal_host: document.getElementById("bootstrap-sab-host-cb").checked,
      sab_low_impact: document.getElementById("bootstrap-sab-low-impact-cb").checked,
      sab_safety: document.getElementById("bootstrap-sab-safety-cb").checked,
      prowlarr_anime_categories: document.getElementById("bootstrap-prowlarr-anime-cb").checked,
      bazarr_link: document.getElementById("bootstrap-bazarr-link-cb").checked,
      bazarr_defaults: document.getElementById("bootstrap-bazarr-defaults-cb").checked,
      arr_auto_unmonitor: document.getElementById("bootstrap-arr-unmonitor-cb").checked,
      arr_delete_empty_folders: document.getElementById("bootstrap-arr-empty-dirs-cb").checked,
      arr_remove_completed: document.getElementById("bootstrap-arr-remove-completed-cb").checked,
      arr_remove_failed: document.getElementById("bootstrap-arr-remove-failed-cb").checked,
    };
  };
  document.getElementById("preview-bootstrap-btn").addEventListener("click", (ev) => withBusyButton(ev.currentTarget, "busy_previewing", async () => {
    resetBootstrapNonce();
    state.bootstrapError = null;
    const extras = readBootstrapExtras();
    if (!extras) return;
    const res = await apiFetch("/api/bootstrap/preview", {
      method: "POST",
      body: JSON.stringify({
        config: state.config,
        discover_keys: document.getElementById("bootstrap-discover-cb").checked,
        preset_profile: document.getElementById("bootstrap-preset-select").value,
        preset_lang: document.getElementById("bootstrap-preset-lang-select").value,
        ...extras,
        lang: state.lang,
      }),
    });
    if (!res.ok) {
      state.bootstrapLastData = null;
      renderBootstrapReport(null, false);
      state.bootstrapError = { err: res.data.error || `HTTP ${res.status}`, hint: res.data.hint || "" };
      renderStoredBanners();
      return;
    }
    state.bootstrapLastData = res.data;
    renderBootstrapReport(res.data, false);
    const plannedCnt = (res.data.summary && res.data.summary.planned) || 0;
    if (state.applyEnabled && res.data.nonce && plannedCnt > 0) {
      state.bootstrapNonce = res.data.nonce;
      state.bootstrapPlanSha = res.data.plan_sha256 || "";
      document.getElementById("bootstrap-hash-display").textContent = `bootstrap plan_sha256: ${state.bootstrapPlanSha}`;
      document.getElementById("bootstrap-confirm-box").classList.remove("hidden");
    }
  }));
  document.getElementById("execute-bootstrap-btn").addEventListener("click", (ev) => withBusyButton(ev.currentTarget, "busy_bootstrapping", async () => {
    state.bootstrapError = null;
    const extras = readBootstrapExtras();
    if (!extras) {
      resetBootstrapNonce();
      return;
    }
    const res = await apiFetch("/api/bootstrap/apply", {
      method: "POST",
      body: JSON.stringify({
        config: state.config,
        discover_keys: document.getElementById("bootstrap-discover-cb").checked,
        preset_profile: document.getElementById("bootstrap-preset-select").value,
        preset_lang: document.getElementById("bootstrap-preset-lang-select").value,
        ...extras,
        nonce: state.bootstrapNonce,
        plan_sha256: state.bootstrapPlanSha,
        confirm_bootstrap: document.getElementById("bootstrap-confirm-cb").checked,
        lang: state.lang,
      }),
    });
    state.bootstrapNonce = "";
    document.getElementById("bootstrap-confirm-box").classList.add("hidden");
    document.getElementById("bootstrap-confirm-cb").checked = false;
    if (!res.ok) {
      state.bootstrapError = { err: res.data.error || `HTTP ${res.status}`, hint: res.data.hint || "" };
      renderStoredBanners();
      return;
    }
    state.bootstrapLastData = res.data;
    renderBootstrapReport(res.data, true);
  }));
  document.getElementById("logout-btn").addEventListener("click", async () => {
    await apiFetch("/api/auth/logout", { method: "POST", body: "{}" });
    state.csrf = "";
    state.schema = null;
    state.catalogs = {};
    state.status = null;
    state.config = null;
    state.plan = null;
    state.applyEnabled = state.savedServerApplyEnabled;
    state.appliedPlanSha = "";
    state.bootstrapLastData = null;
    state.applyResult = null;
    state.startReadiness = null;
    state.startResult = null;
    state.exportStatus = null;
    state.bootstrapError = null;
    resetPendingNonces();
    document.getElementById("bootstrap-discover-cb").checked = false;
    document.getElementById("bootstrap-preset-select").value = "none";
    document.getElementById("bootstrap-preset-lang-select").value = "en";
    document.getElementById("bootstrap-preset-lang-wrap").classList.add("hidden");
    document.getElementById("bootstrap-jf-naming-cb").checked = false;
    document.getElementById("bootstrap-delay-input").value = "0";
    document.getElementById("bootstrap-sab-host-cb").checked = false;
    document.getElementById("bootstrap-sab-low-impact-cb").checked = false;
    document.getElementById("bootstrap-bazarr-link-cb").checked = false;
    document.getElementById("bootstrap-arr-unmonitor-cb").checked = false;
    document.getElementById("bootstrap-arr-empty-dirs-cb").checked = false;
    syncBootstrapDelayUi();
    document.getElementById("bootstrap-result").classList.add("hidden");
    document.getElementById("bootstrap-warnings").classList.add("hidden");
    document.getElementById("bootstrap-summary").classList.add("hidden");
    document.getElementById("bootstrap-table-wrap").classList.add("hidden");
    document.getElementById("bootstrap-next-steps").classList.add("hidden");
    document.getElementById("global-alert").classList.add("hidden");
    state.loginError = false;
    document.getElementById("login-error").classList.add("hidden");
    document.getElementById("export-status").classList.add("hidden");
    document.getElementById("apply-result").classList.add("hidden");
    document.getElementById("start-result").classList.add("hidden");
    applyStaticLabels();
    updateValidPill();
    showLogin();
  });
  document.getElementById("login-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const inp = document.getElementById("token-input");
    const err = document.getElementById("login-error");
    state.loginError = false;
    err.classList.add("hidden");
    const res = await apiFetch("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ token: inp.value.trim() }),
    });
    inp.value = "";
    if (!res.ok) {
      state.loginError = true;
      err.textContent = ui("login_invalid");
      err.classList.remove("hidden");
      return;
    }
    state.loginError = false;
    state.csrf = res.data.csrf_token || "";
    await loadBootstrap();
  });
}

(async function init() {
  bindEvents();
  const sess = await apiFetch("/api/auth/session");
  if (sess.ok) {
    state.applyEnabled = Boolean(sess.data.apply_enabled);
    state.savedServerApplyEnabled = state.applyEnabled;
  }
  setLang("en");
  if (sess.ok && sess.data.authenticated) {
    state.csrf = sess.data.csrf_token || "";
    await loadBootstrap();
  } else {
    showLogin();
  }
})();
