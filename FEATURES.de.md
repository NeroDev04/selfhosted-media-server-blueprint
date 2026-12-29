# Vollständige Funktionsreferenz & Capability Matrix

[English](FEATURES.md) | Deutsch | [← Zurück zur README](README.de.md)

Diese Referenz enthält die vollständige Funktionsmatrix, die drei Speichermodi, alle wichtigen Betriebsbefehle sowie die ehrlichen CI-/Testgrenzen für **Self-Hosted Media Server Blueprint**. Den kompakten Einstieg findest du in [README.de.md](README.de.md).

> [!IMPORTANT]
> **Public Beta (`v0.4.0-beta.2` — Vorabversion):** Zuerst in einer isolierten Testumgebung mit synthetischen Medien testen, Dry-run aktiv lassen und niemals echte Secrets oder ausgefüllte `.env`-Dateien committen. Ausschließlich für eigene oder rechtmäßig erworbene/autorisierte Medien (`lawfully obtained/authorized media`). Upgrade-Hinweise und Release Notes: [CHANGELOG.de.md](CHANGELOG.de.md).

## Drei unterschiedliche Speichermodi (alle standardmäßig AUS / Dry-run)

| Modus | Modul / Skript | Verhalten | Speicherplatz | CI-Testabdeckung |
| :--- | :--- | :--- | :--- | :--- |
| **`auto_retention`** | `scripts/toolkit/sync_auto_retention.py` | Erfordert `MEDIA_SYNC_ENABLE_AUTO_RETENTION` + `CONFIRM_IRREVERSIBLE` + `RETENTION_DELETE_ENABLED` + `DRY_RUN=false` + `--apply`; 80/90/95-%-Hysterese, 60 Tage Erstimport (kein Upgrade-Reset, kein Fallback), Binge-/Favoriten-/Tag-/Stream-/Maintainerr- (Collection-/Rule-Exclusions, Queued-Tie-Break, Post-Delete-Entfernung)/JIT-Prüfungen, Ausschluss deaktivierter Nutzer, Fortsetzungs-sicherer SAB-Slot-Purge (`del_files=False`), max. 1/Zyklus, Stufe-3-SAB-Pause/Resume | **Sofort frei** über `*arr`-API (ohne Quarantäne-Wartezeit) | Irreversibler Löschpfad nur per HTTP-Contract/Fakes; Live-Local-API-E2E prüft Fail-closed-Dry-run-Guard |
| **`season_quarantine`** | `scripts/toolkit/sync_season_quarantine.py`, `scripts/season_quarantine.py` | Verschiebt geprüfte Dateien auf demselben Gerät (`os.rename`) nach `plan_sha256`, Ablaufzeit, `0600`-Manifest + Journal und Live-Re-Check; unterstützt `--action restore\|resume` und separates hash-gesichertes `--action purge` | **Bleibt belegt**, bis manuelles hash-gesichertes Purge läuft | Unit-Tests + hybride Real-FS-Quarantäne/Restore mit Live-Jellyfin-Nutzern/Sessions/Refresh |
| **`deletion_sync`** | `scripts/toolkit/sync_tasks.py` | `deleteFiles=false`; entfernt Metadaten/Anfragen und schreibt nur ein Metadaten-/Anfrage-`recovery_log` | **Dateien unangetastet** | Nur HTTP-Contract-Tests |

## Funktionsmatrix (Capability Matrix)

| Funktion | Status | Compose-Profil / Skript | Sicherer Standard |
| :--- | :--- | :--- | :--- |
| Basis-Medienstreaming (Jellyfin) | Implementiert | Standard (`docker-compose.yml`) | Loopback `127.0.0.1:8096`, Medien `:ro,rslave`, Mount-Guard AN |
| Bibliotheks- & Untertitelverwaltung (Radarr, Sonarr, Bazarr) | Opt-in-Profil | `--profile media-management` | Aus; leere Configs; nur Loopback; Mount-Guard AN |
| Autorisierte Usenet-Tools (SABnzbd, Prowlarr) | Opt-in-Profil | `--profile usenet` | Aus; keine vorkonfigurierten Provider/Indexer; nur Loopback |
| Anfrage-Frontend (Seerr, ungepatchtes Upstream) | Opt-in-Profil | `--profile requests` | Aus; leere Config; nur Loopback; keine Dritt-Patches |
| Retention-Regel-UI (Maintainerr) | Opt-in-Profil | `--profile retention` | Aus; Medien `:ro,rslave`; nur Loopback; eigene Regeln |
| Qualitätsprofil-Sync (Recyclarr v9) & TRaSH-Referenz-Generator | Opt-in-Profil + Stdlib-CLI | `--profile quality-profiles` / `scripts/recyclarr_presets.py` / `templates/recyclarr/` | Aus; referenziert nur offizielle `trash_id`s (keine gebündelten YAML-Dumps, keine Keys/Indexer/Provider); optional `--profile-variant alternative`, `--audio-tier compatible\|hq`, `--codec-pref allow-x265`, `--exclude-dv-no-hdr`, `--naming jellyfin-id` (`jellyfin-imdb`/`jellyfin-tvdb`, Standards byte-identisch, ehrliche Fallbacks); `upgrade.allowed: false`, `delete_old_custom_formats: false`, `reset_unmatched_scores.enabled: false`; Dry-run-Standard; hash-gebundenes `--apply` + `0600`-Backup; Recyclarr-`9.x`-Guard; Standard `RECYCLARR_MEM_LIMIT=384m` (`--doctor`-Hinweis `<384m`, keine Auto-Migration) |
| Reverse Proxy (Caddy `2.11.9-alpine`) | Opt-in-Profil | `--profile proxy` / `templates/caddy/Caddyfile.example` | Aus; strikt `127.0.0.1:8088/8448`; eigene Domain/TLS |
| Lokale API-Verdrahtung (`bootstrap_stack.py` v2) & optionale Erstsetup-Presets | Implementiert (stdlib) | `scripts/bootstrap_stack.py`, `scripts/toolkit/bootstrap_presets.py` | Dry-run-Standard; `--apply --yes`; optionales `O_NOFOLLOW` `--discover-keys` (XML ohne DTD, manuelle `.env` gewinnt); opt-in `--preset conservative` (`--preset-lang en\|de`) sowie getrennte Opt-ins `--jellyfin-id-naming`, `--delay-minutes <15..1440>` (Torrent-Einstellung unverändert), `--sab-allow-internal-host` (additiver exakter Hostname in `host_whitelist`, niemals `*`; `preset=none` prüft vorab und blockiert statt blindem HTTP 400), `--sab-low-impact` (verifizierte `sabnzbd:5.2.0`-Allowlist; pausiert Duplikate über `no_dupes`/`no_smart_dupes=2`, ohne veraltetes `no_series_dupes` & hostabhängige Limits), `--bazarr-link` (Bazarr `1.x` nur Radarr/Sonarr, 0 Provider, `auth.apikey` `O_NOFOLLOW`-Discovery, secret-freies `0600`-Backup, Readback-geprüft), `--arr-auto-unmonitor`, `--arr-delete-empty-folders` (Standard jeweils aus, Readback-geprüft, `0600`-Backup vor Änderung, nur unveränderte Defaults, Major-Versionsprüfung Radarr `7.x`/Sonarr `4.x`/SABnzbd `5.x`/Bazarr `1.x`); Prowlarr→`*arr` (**0 Indexer / 0 Usenet-Server**); keine Redirects/SSRF; Recovery-Gate; Jellyfin/Seerr/Maintainerr-Checklisten in [SERVICE_SETUP.de.md](SERVICE_SETUP.de.md) |
| Modularer Automations-Daemon (`media-sync`) | Implementiert (stdlib) | `--profile automation` / `scripts/media_sync.py` | **Dry-run & nur Vorschläge**; `MEDIA_SYNC_DRY_RUN=false` allein hält Dry-run bewusst aktiv, bis zusätzlich `--apply` per Compose-Override übergeben wird; alle aktiven Tasks standardmäßig `false` |
| 14 opt-in Automations-Task-Loops | Implementiert (stdlib) | `scripts/toolkit/sync_tasks.py`, `scripts/toolkit/sync_collections.py` | `MEDIA_SYNC_ENABLE_*=false`; Änderungen erfordern Triple-Opt-in + Fail-closed-Guards; `plan_sha256` + Cap + atomare Snapshots |
| Optionaler Jellyfin-Branding/CSS-Konfigurator | Implementiert (opt-in) | `scripts/jellyfin_config.py`, `templates/jellyfin/` | Dry-run-Standard; CSS-Sicherheitscheck (kein `javascript:` / externes `@import`); `plan_sha256` + `0600`-Snapshot |
| Automatische 3-Stufen-Dauerlöschung (ohne Quarantäne-Wartezeit) | Implementiert (opt-in) | `scripts/toolkit/sync_auto_retention.py` | AUS; siehe Speichermodi-Tabelle oben |
| Staffel-Retention (Vorschläge + umkehrbare Quarantäne) | Implementiert (opt-in) | `scripts/toolkit/sync_retention.py`, `scripts/toolkit/sync_season_quarantine.py`, `scripts/season_quarantine.py` | Beides `false`; siehe Speichermodi-Tabelle oben |
| Live-Discord-Fortschrittskarten & Cinema-Banner | Implementiert (opt-in) | `scripts/toolkit/sync_live_cards.py`, `scripts/toolkit/sync_pipeline_cards.py`, `scripts/toolkit/sync_banners.py` | `MEDIA_SYNC_LIVE_CARDS_ENABLED=false`; `MEDIA_SYNC_LIVE_CARDS_MODE=simple\|pipeline` (Standard `simple`; `pipeline` gruppiert Serien+Staffel- & Filmkarten mit Staffelpaket-Dedup, Episoden-Bündelung, bestätigten/offenen Ausstrahlungsdaten, Jellyfin-`require_codec`-Verifikation, Failover-Hinweis, Film-Endstatus-Priorität `downloadFailed`, Fallback-Refresh nur bei `mount_ok`, Orphan-Cleanup, opt-in `MEDIA_SYNC_LIVE_CARDS_SHOW_REQUESTER=false` mit realem Seerr-Status, `MEDIA_SYNC_LIVE_CARDS_SHOW_STORAGE=false`, `MEDIA_SYNC_LIVE_CARDS_PUBLIC_URL`); `DISCORD_CARD_STYLE=modern\|classic` (Standard `modern`, nur Darstellung); optionales `MEDIA_SYNC_INSTALL_BANNERS=false` (`pillow==13.0.0`, `960×268`-Cinema- / `960×200`-Speicherstufen- / `960×172`-Status-Banner `attachment://hero.png` Multipart `POST`/`PATCH` + `keep_hero` + statischer wahrheitsgemäßer Alt-Text, `400`/`413`-Textfallback); sekundäre Warnkarten (`unfound_movies`, `backlog_search`-Lockout `<t:ts:R>`, `request_healing`-Lockout, unzugeordneter `orphan_import`, Speichererschöpfung Stufe 1/2/3 & 60s-deduplizierte Bereinigung); `minimize_data=true` (standardmäßig 0 externe Artwork-Abrufe), SSRF-/DNS-/Redirect-/5 MiB-/12 MP-Schutz |
| Expliziter Jellyfin-Benutzerzugriffs-Sync | Implementiert (opt-in) | `scripts/toolkit/sync_access.py` / `templates/media-sync/access-map.example.json` | `MEDIA_SYNC_ENABLE_ACCESS_SYNC=false`; keine Wildcards/Duplikate/Admin-Edits; `plan_sha256` + Pre-Write-Snapshot |
| Ereignis- & Fortschrittskarten (generisches JSON / opt-in Discord) | Implementiert | `scripts/toolkit/sync_cards.py` | Secret-maskiert, dedupliziert, `DISCORD_CARD_STYLE=modern\|classic` (Standard `modern`), Mock-Demo (`--mock-demo`) |
| Import-Health, Dedup, Retry-Circuit-Breaker, Konsistenz-Audit | Implementiert | `scripts/toolkit/sync_media_ops.py` | Read-only-Klassifikation & Vorschläge; TTL-Claims |
| 3-Stufen-Speicherschutz (`80/90/95%`) | Implementiert (nur Vorschläge) | `scripts/toolkit/sync_retention.py` | **In ALLEN Einstellungen strikt proposal-only** (`dry_run=True`, `applied_deletions=[]`, pausiert/resumed SABnzbd nie); alle mutierenden Löschungen sowie Stufe-3-SAB-Pause/Resume laufen ausschließlich über `sync_auto_retention.run_auto_retention_task()` mit expliziten Opt-in-Flags + Journal + JIT-Probe |
| Queue-Monitoring, dynamisches Throttling, Tuning-Diff | Implementiert | `scripts/toolkit/sync_queue.py` | Throttling standardmäßig aus (`SAB_THROTTLE_ENABLED=false`) |
| Lokales Web-Control-Panel (Planung & Bootstrap-Vorschau Standard; Opt-in `--enable-apply`) | Implementiert (stdlib, ohne CDN) | `scripts/web_panel.py`, `scripts/web_panel_static/` | Nur Loopback `127.0.0.1:8787`; kein CORS; Token + `HttpOnly`/`SameSite=Strict` + CSRF + Host/Origin-Checks; ändernde Routen liefern ohne `--enable-apply` `404` (serverseitig fixierte Roots, gemeinsames Lock, Nonce/`plan_sha256`, `run_host_setup=False`, separater Start, In-Memory-Key-Discovery, `.env` unverändert, 0 Indexer; keine Stop-/Down-/Prune-/Update-/Docker-Socket-Routen) |
| Geführter Linux-Installer, `--doctor` & Recovery-Journal | Implementiert (stdlib) | `scripts/install.py`, `scripts/toolkit/installer_core.py`, `scripts/toolkit/installer_doctor.py`, `scripts/toolkit/installer_schema.json`, `scripts/toolkit/installer_i18n.py` | Dry-run-Standard; DE/EN (`--lang en\|de`, EN Standard, kanonisches JSON); Read-only-`--doctor` (keine falschen Port-Konflikte); `0600`-Recovery-Journal + exklusives `flock` + explizites `--resume`; optionales `--start-stack` (Standard NEIN); keine Secrets gespeichert/geloggt |
| Geführter Setup-Wizard (kompatibler Helfer) | Implementiert | `scripts/setup_wizard.py` | Dry-run-Standard; fragt/loggt keine Secrets |
| GPU-Transcoding-Overlays (Intel / VA-API / NVIDIA) | Overlays | `compose/gpu-*.yml` | Standardmäßig aus; nur syntaxgeprüft |
| Optionaler CPU-Thermo-Limiter (Linux `cpufreq`/`hwmon`) | Implementiert (opt-in) | `compose/thermal-linux-example.yml`, `host/systemd/cpu-thermal-limit.service.example` | Dry-run-Standard (`THERMAL_APPLY=false`) |
| Optionaler EBML-Medienintegritätsschutz & Hooks | Implementiert (opt-in, stdlib) | `compose/integrity-hooks.yml`, `scripts/media_integrity_guard.py`, `scripts/sab_integrity_hook.py`, `scripts/arr_post_import_hook.sh` | AUS (nicht in Basis-Compose gemountet); nicht-destruktiv; `unclear` Exit `0`; `.media_integrity_blocked` wird respektiert |
| Monitoring & Logs (socket-proxy, Beszel, Dozzle) | Opt-in-Profil | `--profile monitoring` | Aus; `socket-proxy` strikt intern & GET-only (kein Host-Port `2375`); `beszel-agent` in `default` + `socket-proxy-net` |
| Update-Sammler (Diun) + Read-only-Bericht | Implementiert | `--profile updates` / `scripts/container_update_report.py` | Nur Hinweise; Auto-Updates dauerhaft aus |
| Optionaler Host-OS-Wartungshelfer | Implementiert | `scripts/host_maintenance.py` | Dry-run-Standard; leere Trusted-Origin-Allowlist fail-closed; kein Auto-Reboot |
| Backup & sicheres Restore (Online-SQLite + Guards) | Implementiert | `scripts/backup_configs.sh`, `scripts/restore_from_backup.sh` | `.env` ausgeschlossen & Pruning aus; erhält `compose/`-, `scripts/`-, `host/`-Unterordner und sichert `requirements-banners.txt` (PR #81); generisches optionales `rclone` |
| Autoheal (`docker.sock` RW) | Opt-in-Profil | `--profile autoheal` | Aus; Non-Root `65534:${DOCKER_GID:-65534}`; nur Label `autoheal=true`; siehe [SECURITY.md](SECURITY.md) |
| Fernzugriff (Cloudflare Tunnel / Tailscale) | Opt-in-Profile | `--profile remote-cloudflare` / `remote-tailscale` | Aus; leere Tokens / keine Default-Tailnet-Werte |
| Browser-IDE (`code-server`) | Opt-in-Profil | `--profile tools` | Aus; nur Loopback; startet nicht ohne Passwort |
| Dritt-UI-Themes / Binär-Patches | **Ausgeschlossen** | Links zur Upstream-Doku | Vermeidet unlizenzierte Assets & fragile Patches |
| Vorkonfigurierte Indexer, Provider oder Qualitäts-YAMLs | **Ausgeschlossen** | Links zur Upstream-Doku | Nutzer pflegen nur eigene autorisierte Quellen |
| Automatisches Löschen / Auto-Update / Auto-Reboot | **Standardmäßig aus** | Nur explizite Opt-in-Gates | Fail-closed-Sicherheitsmodell |

## Sichere Standardeinstellungen

- **Nur Loopback-Ports:** Alle veröffentlichten Ports binden an `${BIND_ADDRESS:-127.0.0.1}`.
- **Leere Secrets:** Sämtliche Keys, Passwörter, Tokens und Provider-URLs in [`.env.example`](.env.example) sind leer.
- **Fail-closed Mount-Guards:** Mediencontainer starten nicht ohne Mount-Canary bzw. (falls aktiv) auf dem Root-Dateisystem.
- **Keine Secret-Ausgabe:** HTTP-Clients, Karten, Benachrichtigungen und Fehlermeldungen maskieren Query-Secrets, Bearer-Tokens und Webhook-Tokens.
- **Reine Python-Standardbibliothek:** Alle Hilfsskripte, `install.py`, `web_panel.py`, `media_sync.py` und `setup_wizard.py` benötigen keine Dritt-Pakete.

## Häufige Befehle

```bash
# Geführter Linux-Installer & Read-only-Doctor (Dry-run standardmäßig; --lang en ist Standard)
python3 scripts/install.py --lang de
python3 scripts/install.py
python3 scripts/install.py --lang de --doctor
python3 scripts/install.py --doctor --json
python3 scripts/install.py --lang de --list-options
python3 scripts/install.py --plan --json

# Optionales lokales Web-Control-Panel (nur 127.0.0.1:8787; Standard read-only)
python3 scripts/web_panel.py
# Explizites Opt-in für lokal autorisiertes Apply & separaten Stack-Start
python3 scripts/web_panel.py --enable-apply

# Lokale API-Verdrahtung v2 prüfen (Dry-run standardmäßig, 0 Indexer; optional --discover-keys)
python3 scripts/bootstrap_stack.py --loopback --dry-run
python3 scripts/bootstrap_stack.py --discover-keys --config-dir ./runtime/config --profiles media-management,usenet --loopback --dry-run --lang de --human

# Mock-Ereignisse & Fortschrittskarten (keine Netzwerk-/Dateisystemänderungen)
python3 scripts/media_sync.py --mock-demo

# media-sync-Konfiguration prüfen & einen Read-only-Zyklus ausführen
python3 scripts/media_sync.py --config-check
python3 scripts/media_sync.py --once --dry-run

# Isolierte Unit-, Integrations- und Compose-Tests
./scripts/run_tests.sh
docker compose config >/dev/null

# Read-only Health-Check, Medien-Audit & einzelne EBML-Prüfung
python3 scripts/healthcheck.py --data-dir ./runtime/data --media-dir ./runtime/media --jellyfin-url http://127.0.0.1:8096
python3 scripts/media_audit.py /pfad/zu/eigenen-medien --type movie --probe
python3 scripts/media_integrity_guard.py check-file /pfad/zu/video.mkv --json

# SQLite-konsistente Backup- & sichere Restore-Vorschauen
./scripts/backup_configs.sh --dry-run
./scripts/restore_from_backup.sh --dry-run /pfad/zu/backup.tar.gz

# Read-only Container-Update-Bericht, kontrollierter digest-gepinnter CLI-Updater & Wartungs-Dry-run
python3 scripts/container_update_report.py --dry-run
python3 scripts/update_stack.py --services radarr --target radarr=lscr.io/linuxserver/radarr:<TAG>@sha256:<DIGEST> --lang de
./scripts/docker_maintenance.sh --dry-run
```

## Verifizierter CI-Stand & ehrliche Grenzen

- **Verifiziert in CI (nativ Dual-Arch, 0 Skips):** Native **`linux/amd64`- (`ubuntu-24.04`) & `linux/arm64`- (`ubuntu-24.04-arm`)** Matrizen (geprüft via `scripts/verify_ci_arch.sh`, keine QEMU-Emulation; alle 21 gepinnten Images auf Dual-Arch-Manifeste geprüft), Python `3.12` (Stdlib-only-Runtime; die CI installiert gepinntes `requirements-banners.txt` + `ffmpeg`/`ffprobe` + Noto-Fonts ausschließlich für vollständige Testabdeckung sowie `playwright==1.66.1` nur für optionale Screenshot-CI-Artefakte), GNU Bash `5.2`, Docker Compose `v2.40+`; **404/404** isolierte Unit-/Integrationstests mit **0 Skips in CI** (lokale Läufe ohne `ffmpeg`/`ffprobe` überspringen `test_real_ffprobe_sample_rejection`; u. a. Backup-/Restore-Unterordner-Erhalt + `requirements-banners.txt` + 5 Phase-1-Symlink-/Typkonflikt-Guards, `web_panel.py --authorized-data-root`-`CONFIG_DIR`-Priorität & Block-C-Flags, Maintainerr-`3.34.0`-Vertrag, Retention-/Auto-Retention-/Staffel-Quarantäne-/Deletion-Sync-Guards, Healing-/Import-/Orphan-/Backlog-/Usenet-Cleanup-Parität, Pipeline-/Live-Card-/Cinema-Banner-Rendering mit SSRF- & Decompression-Bomb-Schutz, Recyclarr-`9.1.0`-Generator + Live-Sync/Repeat, `bootstrap_stack.py` v2 + `bootstrap_presets.py` inkl. `--bazarr-link` & `--sab-allow-internal-host`, `ScanGuard` + Jellyfin-12-`RefreshLibrary`-Pause/Restore, Read-only-`--doctor` & Crash-Recovery, `UpdateStack`-Unit + isolierter Container-E2E, DE/EN-Installer-Parität, EBML-Integritätsschutz/Hooks sowie In-Process-HTTP-Vertragstests für 14 opt-in `media-sync`-Tasks — **keine** Live-Upstream-Mutationen für rein vertragstestbasierte Tasks); ShellCheck (`--severity=error`); CodeQL (`actions`, `javascript-typescript`, `python`); Compose-Validierung über Basis + **13 Profile / 20 Dienste + 5 Overlays**; **`web-panel-apply-e2e`**; gehärtete `media-sync`-Builds (Standard stdlib, `INSTALL_FFMPEG=true`, `INSTALL_BANNERS=true`); Clean-Host **Single-Tier, Two-Tier & offizieller CLI-Installer-E2E** (`e2e-installer`: `install.py --plan`, Schutzgates, plain `--apply --yes`, explizites `--start-stack`, `--doctor`, idempotenter Secret-Erhalt, `--resume`, modulares `media-management,usenet,automation` + `integrity-hooks`); **Optional-Profiles-E2E** (`bazarr`, `seerr`, `maintainerr` `:ro`, lokaler `caddy`-Proxy ohne ACME, `socket-proxy` strikt intern ohne Host-Port & GET-only `405`, `beszel` + `beszel-agent` mit realen Container-Metriken über `socket-proxy-net`, `dozzle`, `diun`, Non-Root-`autoheal` mit selektivem Neustart nur gelabelter ungesunder Container, `code-server`, `recyclarr:9.1.0`-CLI-Smoke); **Live-Local-API-E2E**; sowie **visueller Browser-E2E (`e2e-visual-browser.yml`)** mit 14-Tage-Artefakten synthetischer PNG-Screenshots für `EN`/`DE`, `1280×800` & `390×844` auf `amd64`/`arm64`.
- **Zusätzliche Live-ARM64-Rootful-Verifikation (synthetische Daten, nutzergemeldet):**
  - **Restore-Prüfung (BP87r, `c873cef`):** 979 wiederhergestellte Dateien, 9/9 reale Dienst-DBs (`quick_check`), Pfade/Hashes/Modi, 5 negative Fail-closed-Fälle, Legacy-Restore ohne `requirements-banners.txt`, frischer `media-sync`-Build sowie Jellyfin-Login/Favorit/Resume/HTTP 206 bestanden.
  - **Full-Stack-Prüfung (BP88):** frisches `media-sync`-Image mit Pillow/`ffprobe`, echte synthetische `*arr`/SAB-Importe (identischer Hash), `first_import_scan` in `4 s` verifiziert (`0600`-State, 0 Extra-Scans nach Neustart), `MEDIA_SYNC_DRY_RUN=false` allein lässt ohne `--apply` bewusst Dry-run aktiv, `10 MiB`-Mindestgröße (`media_server_checks.py: MIN_MEDIA_SIZE_BYTES`) erklärt unplayable-Testfixture, lokaler Discord-Transport `POST`/`429`/Clamp/Recovery/`PATCH` ohne PNG-Reupload + Noto-Umlaute grün (**kein neuer echter Discord-API-Test**), Recyclarr `384m` DE-1080p ließ beim ersten Sync `28` Quality Sizes pending (Upstream `9.1.0`) → zweiter Sync → Preview `0/0/0` (DE-4K sofort `0/0/0`), `integrity-hooks` und `code-server` live grün.
- **Web-Control-Panel, Rootful vs. Rootless & feste Namen:** `scripts/web_panel.py` bleibt standardmäßig strikt read-only / plan-only / Bootstrap-Vorschau-only (`404` auf ändernden Routen). Erst `--enable-apply` schaltet lokal autorisiertes `.env`/State-Apply, separaten readiness-geprüften Start und opt-in `bootstrap_stack.py`-v2-API-Verdrahtung frei (Key-Discovery nur im RAM, `.env` unverändert, 0 Indexer, optionales `bazarr_link` mit 0 Providern, Seerr/Maintainerr manuell geführt; keine Stop-/Down-/Prune-/Update-/Host-Setup-/rohen Docker-Socket-Routen). **Standard-Rootful-Docker ist der empfohlene Betriebsmodus.** **Rootless Docker (`PUID > 0`) gilt ausdrücklich nicht als voll unterstützt** — reproduzierbare `EACCES`-/Subuid-Grenzen betreffen `media-sync`, `seerr`, `maintainerr`, `beszel`, `*arr`-Root-Folder und Live-Backup-Archivierung (`docker unshare` existiert in Docker nicht; siehe [FIRST_RUN.md](FIRST_RUN.md#9-rootless-docker-notes--upstream-log-hygiene)). Feste Container- und Netznamen (`media-net`, `socket-proxy-net`) verhindern parallele Stacks auf demselben Docker-Daemon trotz abweichendem `COMPOSE_PROJECT_NAME` (fail-closed Kollisionscheck ergänzt). Beobachtung aus den ARM64-Läufen unter `compact`: Bazarr lag im Idle bei ca. `187.6–241 / 256 MiB` (knappe Reserve — als Messung dokumentiert, Limit nicht willkürlich geändert).
- **Nicht laufzeitverifiziert / ausgeschlossen / Scan-Guard- & SAB-Queue-Grenzen:** Der Scan-Guard (`scripts/toolkit/scan_guard.py`) kann weder Jellyfins Echtzeit-`LibraryMonitor` (`inotify`), manuell in der UI ausgelöste Scans noch interne geplante `*arr`-Disk-Rescans pausieren; kontrollierte Updates (`scripts/update_stack.py`) sind CLI-only. **Bewusst sicherere Fail-closed-Parität beim Usenet-Cleanup:** Das Dateisystem-Cleanup für veraltete unreferenzierte Ordner und `_FAILED_`/`_UNPACK_`-Temp-Dateien bleibt hinter Opt-in und JIT-Schreibprobe aktiv; die automatische Löschung unklarer SABnzbd-Queue-Slots ist hingegen bewusst deaktiviert, weil SABnzbds Read-only-API (`mode=queue`) keine belastbare Herkunft pro Slot liefert (unklare Slots werden behalten und nur als deduplizierte Read-only-Diagnose gemeldet). Weiterhin **nicht** CI-verifiziert bzw. ausgeschlossen (credential-/hardwareabhängig oder destruktiv): Live-Discord-Webhook-API (nur lokaler Transport-Mock getestet), `beszel-agent`-Hub-Pairing, `remote-cloudflare`, `remote-tailscale`, externes Caddy-ACME/Let's-Encrypt-TLS, Live-Upstream-Mutationen für `*arr`-Löschungen, Seerr, Maintainerr, `sab_queue_control`-Purges, vollständige Live-Sonarr-Quarantäne (nur Contract/Hybrid getestet), macOS/Windows/Podman, Hardware-GPU-Overlays, `cpu_thermal_limit.py` auf echten Sensoren, `host_maintenance.py --apply` mit echtem `apt`, echte Usenet-Provider/Indexer, echte Downloads, eigene Branding-Themes/Banner, Binär-Patches, private `ScheduledTasks/*.js`, Seerr-Rollen-Sync, blindes `usenet_cleanup.emergency()` und proprietäres Client-Homescreen-YAML.
- **Architekturentscheidungen & bewusst ausgeschlossene Muster:** `build_panorama_embed_payload()` ist ausdrücklich ein Read-only-Bibliotheks-/Preview-Helper (wird nicht von der `media_sync`-Daemon-Schleife gesendet). `deletion_sync` Fall B (`removed-from-app`-Kaskadenlöschung) ist bewusst ausgeschlossen zugunsten von Fall A mit `plan_sha256` + `recovery_log`. Laufzeit-Patches (`seerr-patches/`), proprietäres Client-Homescreen-YAML, Jellyfin-`User.Configuration`-Sync und Seerr-Rollen-Bitmasken-Sync bleiben aus dem Blueprint-Kern ausgeschlossen (manuell/individuell). `SSD_EMERGENCY_FREE_GB` ist deprecated/entfernt (nicht-fataler Hinweis in `--config-check`, falls gesetzt); blinde Emergency-SSD-Wipes bleiben bewusst ausgeschlossen.
- `scripts/backup_configs.sh` nutzt die GNU-`tar`-Option `--warning=no-file-changed` (das Konfigurationsarchiv selbst erstellt Python `tarfile`).
- `templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example` verändert ein Binary im `linuxserver/jellyfin`-Container und muss nach jedem Image-Update neu geprüft werden.
- Vor der Einrichtung von Usenet-Providern, Indexern, Qualitätsprofilen oder Anfrage-Workflows sollte stets die offizielle Upstream-Dokumentation konsultiert werden.
