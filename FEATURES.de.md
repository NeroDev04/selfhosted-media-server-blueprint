# Vollständige Funktionsreferenz & Capability Matrix

[English](FEATURES.md) | Deutsch | [← Zurück zur README](README.de.md)

Diese Referenz enthält die vollständige Funktionsmatrix, die drei Speichermodi, alle wichtigen Betriebsbefehle sowie die ehrlichen CI-/Testgrenzen für **Self-Hosted Media Server Blueprint**. Den kompakten Einstieg findest du in [README.de.md](README.de.md).

> [!IMPORTANT]
> **Public Beta (`v0.4.0-beta.1` — Vorabversion):** Zuerst in einer isolierten Testumgebung mit synthetischen Medien testen, Dry-run aktiv lassen und niemals echte Secrets oder ausgefüllte `.env`-Dateien committen. Ausschließlich für eigene oder rechtmäßig erworbene/autorisierte Medien (`lawfully obtained/authorized media`). Upgrade-Hinweise und Release Notes: [CHANGELOG.de.md](CHANGELOG.de.md).

## Drei unterschiedliche Speichermodi (alle standardmäßig AUS / Dry-run)

| Modus | Modul / Skript | Verhalten | Speicherplatz | CI-Testabdeckung |
| :--- | :--- | :--- | :--- | :--- |
| **`auto_retention`** | `scripts/toolkit/sync_auto_retention.py` | Erfordert `MEDIA_SYNC_ENABLE_AUTO_RETENTION` + `CONFIRM_IRREVERSIBLE` + `RETENTION_DELETE_ENABLED` + `DRY_RUN=false` + `--apply`; 80/90/95-%-Hysterese, 60 Tage Erstimport (kein Upgrade-Reset, kein Fallback), Binge-/Favoriten-/Tag-/Stream-/Maintainerr-/JIT-Prüfungen, max. 1/Zyklus, Stufe-3-SAB-Pause/Resume | **Sofort frei** über `*arr`-API (ohne Quarantäne-Wartezeit) | Irreversibler Löschpfad nur per HTTP-Contract/Fakes; Live-Local-API-E2E prüft Fail-closed-Dry-run-Guard |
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
| Qualitätsprofil-Sync (Recyclarr, One-Shot) | Opt-in-Profil | `--profile quality-profiles` / `templates/recyclarr/` | Aus; nur neutrale Starter-Skelette; keine gebündelten Profile/Keys |
| Reverse Proxy (Caddy `2.11.9-alpine`) | Opt-in-Profil | `--profile proxy` / `templates/caddy/Caddyfile.example` | Aus; strikt `127.0.0.1:8088/8448`; eigene Domain/TLS |
| Lokale API-Verdrahtung (`bootstrap_stack.py` v2) | Implementiert (stdlib) | `scripts/bootstrap_stack.py` | Dry-run-Standard; `--apply --yes`; optionales `O_NOFOLLOW` `--discover-keys` (XML ohne DTD, manuelle `.env` gewinnt); Prowlarr→`*arr` (**0 Indexer**); keine Redirects/SSRF; Recovery-Gate; Seerr/Bazarr bewusst manuell |
| Modularer Automations-Daemon (`media-sync`) | Implementiert (stdlib) | `--profile automation` / `scripts/media_sync.py` | **Dry-run & nur Vorschläge**; alle aktiven Tasks standardmäßig `false` |
| 14 opt-in Automations-Task-Loops | Implementiert (stdlib) | `scripts/toolkit/sync_tasks.py`, `scripts/toolkit/sync_collections.py` | `MEDIA_SYNC_ENABLE_*=false`; Änderungen erfordern Triple-Opt-in + Fail-closed-Guards; `plan_sha256` + Cap + atomare Snapshots |
| Optionaler Jellyfin-Branding/CSS-Konfigurator | Implementiert (opt-in) | `scripts/jellyfin_config.py`, `templates/jellyfin/` | Dry-run-Standard; CSS-Sicherheitscheck (kein `javascript:` / externes `@import`); `plan_sha256` + `0600`-Snapshot |
| Automatische 3-Stufen-Dauerlöschung (ohne Quarantäne-Wartezeit) | Implementiert (opt-in) | `scripts/toolkit/sync_auto_retention.py` | AUS; siehe Speichermodi-Tabelle oben |
| Staffel-Retention (Vorschläge + umkehrbare Quarantäne) | Implementiert (opt-in) | `scripts/toolkit/sync_retention.py`, `scripts/toolkit/sync_season_quarantine.py`, `scripts/season_quarantine.py` | Beides `false`; siehe Speichermodi-Tabelle oben |
| Live-Discord-Fortschrittskarten (Edit-in-Place) | Implementiert (opt-in) | `scripts/toolkit/sync_live_cards.py` | `MEDIA_SYNC_LIVE_CARDS_ENABLED=false`; `minimize_data=true`, ohne Redirects, Host-Allowlist, `https://`-Poster + DNS-Check, Backoff |
| Expliziter Jellyfin-Benutzerzugriffs-Sync | Implementiert (opt-in) | `scripts/toolkit/sync_access.py` / `templates/media-sync/access-map.example.json` | `MEDIA_SYNC_ENABLE_ACCESS_SYNC=false`; keine Wildcards/Duplikate/Admin-Edits; `plan_sha256` + Pre-Write-Snapshot |
| Ereignis- & Fortschrittskarten (generisches JSON / opt-in Discord) | Implementiert | `scripts/toolkit/sync_cards.py` | Secret-maskiert, dedupliziert, Mock-Demo (`--mock-demo`) |
| Import-Health, Dedup, Retry-Circuit-Breaker, Konsistenz-Audit | Implementiert | `scripts/toolkit/sync_media_ops.py` | Read-only-Klassifikation & Vorschläge; TTL-Claims |
| 3-Stufen-Speicherschutz (`80/90/95%`) | Implementiert | `scripts/toolkit/sync_retention.py` | **Keine Löschung** ohne Triple-Opt-in (`apply` + `MEDIA_SYNC_DRY_RUN=false` + `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true`) + JIT-Probe |
| Queue-Monitoring, dynamisches Throttling, Tuning-Diff | Implementiert | `scripts/toolkit/sync_queue.py` | Throttling standardmäßig aus (`SAB_THROTTLE_ENABLED=false`) |
| Lokales Web-Control-Panel (Planung & Bootstrap-Vorschau Standard; Opt-in `--enable-apply`) | Implementiert (stdlib, ohne CDN) | `scripts/web_panel.py`, `scripts/web_panel_static/` | Nur Loopback `127.0.0.1:8787`; kein CORS; Token + `HttpOnly`/`SameSite=Strict` + CSRF + Host/Origin-Checks; ändernde Routen liefern ohne `--enable-apply` `404` (serverseitig fixierte Roots, gemeinsames Lock, Nonce/`plan_sha256`, `run_host_setup=False`, separater Start, In-Memory-Key-Discovery, `.env` unverändert, 0 Indexer; keine Stop-/Down-/Prune-/Update-/Docker-Socket-Routen) |
| Geführter Linux-Installer, `--doctor` & Recovery-Journal | Implementiert (stdlib) | `scripts/install.py`, `scripts/toolkit/installer_core.py`, `scripts/toolkit/installer_doctor.py`, `scripts/toolkit/installer_schema.json`, `scripts/toolkit/installer_i18n.py` | Dry-run-Standard; DE/EN (`--lang en\|de`, EN Standard, kanonisches JSON); Read-only-`--doctor` (keine falschen Port-Konflikte); `0600`-Recovery-Journal + exklusives `flock` + explizites `--resume`; optionales `--start-stack` (Standard NEIN); keine Secrets gespeichert/geloggt |
| Geführter Setup-Wizard (kompatibler Helfer) | Implementiert | `scripts/setup_wizard.py` | Dry-run-Standard; fragt/loggt keine Secrets |
| GPU-Transcoding-Overlays (Intel / VA-API / NVIDIA) | Overlays | `compose/gpu-*.yml` | Standardmäßig aus; nur syntaxgeprüft |
| Optionaler CPU-Thermo-Limiter (Linux `cpufreq`/`hwmon`) | Implementiert (opt-in) | `compose/thermal-linux-example.yml`, `host/systemd/cpu-thermal-limit.service.example` | Dry-run-Standard (`THERMAL_APPLY=false`) |
| Optionaler EBML-Medienintegritätsschutz & Hooks | Implementiert (opt-in, stdlib) | `compose/integrity-hooks.yml`, `scripts/media_integrity_guard.py`, `scripts/sab_integrity_hook.py`, `scripts/arr_post_import_hook.sh` | AUS (nicht in Basis-Compose gemountet); nicht-destruktiv; `unclear` Exit `0`; `.media_integrity_blocked` wird respektiert |
| Monitoring & Logs (socket-proxy, Beszel, Dozzle) | Opt-in-Profil | `--profile monitoring` | Aus; `socket-proxy` GET-only; nur Loopback |
| Update-Sammler (Diun) + Read-only-Bericht | Implementiert | `--profile updates` / `scripts/container_update_report.py` | Nur Hinweise; Auto-Updates dauerhaft aus |
| Optionaler Host-OS-Wartungshelfer | Implementiert | `scripts/host_maintenance.py` | Dry-run-Standard; leere Trusted-Origin-Allowlist fail-closed; kein Auto-Reboot |
| Backup & sicheres Restore (Online-SQLite + Guards) | Implementiert | `scripts/backup_configs.sh`, `scripts/restore_from_backup.sh` | `.env` ausgeschlossen & Pruning aus; generisches optionales `rclone` |
| Autoheal (`docker.sock` RW) | Opt-in-Profil | `--profile autoheal` | Aus; nur Label `autoheal=true`; siehe [SECURITY.md](SECURITY.md) |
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

- **Verifiziert in CI / Linux-Testumgebung:** Linux `x86_64`, Python `3.12` (nur Stdlib), GNU Bash `5.2`, Docker Compose `v2.40+`; **179/179** isolierte Unit-/Integrationstests (inkl. `ScanGuardTests` für Mount-Ausfall/Fallback/Flapping/Neustart/I-O/Doctor + Live-Jellyfin-12-`RefreshLibrary`-Trigger-Pause/Wiederherstellung, `UpdateStackUnitTests` und realem isoliertem Container-E2E `update-stack-e2e` mit Dry-run, gesundem digest-gepinntem Update, verifiziertem SQLite-Backup, unverändertem Geschwistercontainer und absichtlichem HTTP-503-Health-Failure-Rollback, `WebPanelBootstrapIntegrationTests`, `WebPanelAuthorizedApplyTests`, `setup_host.sh --create-canary`-Tests, strikten Doctor-HTTP-Probe-Tests, Rootless-Docker-Subuid-/`EACCES`-/HTTP-400-Sanitizing-Tests, numerischer Env-Diff-Gleichheit, `bootstrap_stack.py`-v2-Key-Discovery-/Proxy-Bypass-/Redirect-/SSRF-/Recovery-Gate-/Prowlarr-Tests, Read-only-`--doctor` & `SIGKILL`-Crash-Recovery/Lock/Resume-Tests, Sicherheits-/Paritäts-/DE-Lokalisierungs-/Export-Tests für das lokale Web-Control-Panel, DE/EN-Installer-Parität, optionalem `--start-stack`, EBML-Integritätsschutz & SABnzbd-/ARR-Hooks, automatischer 3-Stufen-Retention, umkehrbarer Staffel-Quarantäne, Daemon-Shutdown-Restore, SABnzbd-5.x-`set_config`-Regressionstests, Jellyfin-12-Polling und In-Process-HTTP-Vertragstests für 14 opt-in `media-sync`-Tasks — **keine** Live-Upstream-Mutationen für rein vertragstestbasierte Tasks); ShellCheck (`--severity=error`); Compose-Validierung über Basis + **13 Profile / 20 Dienste + 5 Overlays**; **`web-panel-apply-e2e`** (isoliertes minimales Compose-Apply+Start über den `--enable-apply`-HTTP-Flow); gehärtete `media-sync`-Builds (mit/ohne `INSTALL_FFMPEG=true`); Clean-Host **Single-Tier & Two-Tier E2E**; **Optional-Profiles-E2E** (`bazarr`, `seerr`, `maintainerr` `:ro`, lokaler `caddy`-Proxy ohne ACME, `socket-proxy` GET-only `405`, `beszel`, `dozzle`, `diun`, `autoheal`, `code-server`, `recyclarr:9.1.0`-CLI-Smoke); und **Live-Local-API-E2E** (`bootstrap_stack.py` + Web-Control-Panel-Bootstrap-Vorschau/Apply/Re-Check gegen gepinnte Prowlarr/Radarr/Sonarr mit 0 Indexern und unveränderter `.env`, `media-sync`-Lesezugriffe/Auth-Isolation/Missing-Mount/Dry-run-Schutz, Jellyfin-12-Bereitschaft + `access_sync` + Branding + `user_watch_items` + Live-`BoxSet`-Entfernung bei Erhalt des synthetischen Films & `.mp4`, SABnzbd-5.2.0-`speedlimit`/`misc`-Tuning/Apply/Restore + `pause`/`resume` + `is_throttled` + `queue_control`-Dry-run, Radarr-`qualityprofile`/`manualimport`/`unfound_movies`, hybride Real-FS-Staffel-Quarantäne/Restore, Auto-Retention-Fail-closed-Check und Recyclarr `v9.1.0 sync --preview`).
- **Status Web-Control-Panel & Hinweis zur Prüfung:** `scripts/web_panel.py` bleibt standardmäßig strikt read-only / plan-only / Bootstrap-Vorschau-only (`404` auf ändernden Routen). Erst `--enable-apply` auf der CLI schaltet lokal autorisiertes `.env`/State-Apply, separaten readiness-geprüften Stack-Start und opt-in `bootstrap_stack.py`-v2-API-Verdrahtung frei (Key-Discovery nur im RAM, `.env` unverändert, 0 Indexer, Seerr/Bazarr manuell; keine Stop-/Down-/Prune-/Update-/Host-Setup-/rohen Docker-Socket-Routen). Separat nachgetestet auf Ubuntu 26.04.1 ARM64 / Rootless Docker `29.10.2` / Desktop (`1280×800`) & Mobil (`390×844`): PR #22 (`6af60121`) bestätigte Dual-Canaries, alle 6 nativen Container healthy, `doctor` Exit `0`, fail-closed amber Key-Discovery-Warnungen + `EACCES`, manuellen `SABnzbd`-`host_whitelist`- & Kategorien-Flow (`CREATED` → `EXISTS`, `0` Indexer/Server/Duplikate/Leaks) sowie keinen Seitenüberlauf; der Nachtest nach PR #23 (`9121686`) bestätigte den UI-/i18n-Feinschliff mit `8/8 PASS` (scrollbare Bootstrap-Tabelle, `/favicon.ico` `204`, Live-DE/EN-Übersetzung für Login-Fehler, Start-Blocker, Warnungen und HTTP-400-Hinweise, sofortige DE-Step-Pills, keine Konsolenfehler oder Secret-Treffer; die Headless-CI besitzt kein Browser-Binary). Rootless-Docker-Hinweis: `docker unshare` existiert in der Docker-CLI nicht (`podman unshare` ist Podman-exklusiv); Standard-Rootful-Docker bleibt empfohlener Standard, während Rootless-`PUID > 0`-Root-Folder-Schreibvorgänge in [FIRST_RUN.md](FIRST_RUN.md) ehrlich als Einschränkung dokumentiert sind. Beobachtung aus den ARM64-Läufen unter `compact`: Bazarr lag im Idle bei ca. `187.6–241 / 256 MiB` (knappe Reserve — als Messung dokumentiert, ohne das Limit willkürlich anzuheben).
- **Nicht laufzeitverifiziert / ausgeschlossen / Scan-Guard-Grenzen:** Der Scan-Guard (`scripts/toolkit/scan_guard.py`) kann weder Jellyfins Echtzeit-`LibraryMonitor` (`inotify`), manuell in der UI ausgelöste Scans noch interne geplante `*arr`-Disk-Rescans pausieren; kontrollierte Updates (`scripts/update_stack.py`) sind CLI-only. Ebenfalls nicht CI-verifiziert bzw. ausgeschlossen: `beszel-agent` (benötigt Hub-Key/Token), `remote-cloudflare`, `remote-tailscale`, externes Caddy-ACME/Let's-Encrypt-TLS, Live-Discord-Webhooks, Live-Upstream-Mutationen für `*arr`-Import/Löschung, Seerr, Maintainerr, `sab_queue_control`-Purges, vollständige Live-Sonarr-Quarantäne (nur Contract/Hybrid getestet), `arm64`/`aarch64`-CI-Runner, macOS/Windows/Podman, Hardware-GPU-Overlays, `cpu_thermal_limit.py` auf echten Sensoren, `host_maintenance.py --apply` mit echtem `apt`, echte Usenet-Provider/Indexer, echte Downloads, echte `*arr`-Löschungen, eigene Branding-Themes/Banner, Binär-Patches, private `ScheduledTasks/*.js`, Seerr-Rollen-Sync, blindes `usenet_cleanup.emergency()` und proprietäres Client-Homescreen-YAML.
- `scripts/backup_configs.sh` nutzt GNU-`tar`-Optionen (`--transform`, `--warning=no-file-changed`).
- `templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example` verändert ein Binary im `linuxserver/jellyfin`-Container und muss nach jedem Image-Update neu geprüft werden.
- Vor der Einrichtung von Usenet-Providern, Indexern, Qualitätsprofilen oder Anfrage-Workflows sollte stets die offizielle Upstream-Dokumentation konsultiert werden.
