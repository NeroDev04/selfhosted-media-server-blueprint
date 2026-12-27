# Self-Hosted Media Server Blueprint

[English](README.md) | Deutsch

[![CI](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/ci.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/ci.yml)

> [!WARNING]
> **Public Beta (`v0.3.0-beta.1` — Feature-Parity-Meilenstein):** Die automatisierte CI verifiziert **141 Unit-/Integrationstests** (inkl. geführtem Linux-Installer mit optionalem, standardmäßig deaktiviertem `--start-stack`, opt-in EBML-Integritätsschutz & SABnzbd-/ARR-Hooks, opt-in automatischer 3-Stufen-Retention mit simulierten Tag-59-/Tag-60-/Upgrade-Reset-/Binge-/Stufe-2-/Stufe-3-/SAB-Pause-Resume-Tests, umkehrbarer Staffel-Quarantäne auf demselben Gerät samt Restore/Resume/separatem Purge, Daemon-Shutdown-Restore, SABnzbd-5.x-`set_config`-Regressionstests, Jellyfin-12-Boot-Polling sowie In-Process-HTTP-Vertragstests für 14 opt-in `media-sync`-Task-Loops, Live-Discord-Fortschrittskarten, expliziten Access-Sync, `jellyfin_config.py`, `sync_collections.py` und abgesicherten Deletion-/Seerr-Sync), **Docker-Compose-Validierung** (Basis-Stack, 13 optionale Profile / 20 Dienste, 5 Overlays), **ShellCheck**, gehärtete **`media-sync`-Container-Builds**, **Clean-Host Single-Tier- & Two-Tier-E2E**, **Optional-Profiles-E2E** (`bazarr`, `seerr`, `maintainerr`, lokaler `caddy`-Proxy, `socket-proxy` GET-only, `beszel`, `dozzle`, `diun`, `autoheal`, `code-server` sowie `recyclarr`-CLI-Smoke) und **Live-Local-API-E2E** (`bootstrap_stack.py`, `media-sync`-Lesezugriffe/Auth-Isolation/Missing-Mount/Dry-run-Schutz, Jellyfin-12-Bereitschaft + `access_sync` + Branding + `user_watch_items` + Live-`BoxSet`-Entfernung bei Erhalt des synthetischen Films & `.mp4`, SABnzbd-5.2.0-`speedlimit`/`misc`-Tuning/Apply/Restore + `pause`/`resume` + `is_throttled` + `queue_control`-Dry-run, Radarr-`qualityprofile`/`manualimport`/`unfound_movies`, hybride Real-FS-Staffel-Quarantäne/Restore sowie Recyclarr-v9.1.0-`sync --preview`). **Drei unterschiedliche Speichermodi (alle standardmäßig AUS/Dry-run):** `auto_retention` (sofortige irreversible Speicherfreigabe per `*arr`-API ohne zusätzliche Quarantäne-Wartezeit; in CI nur per HTTP-Contract/Fakes getestet), `season_quarantine` (umkehrbare Verschiebung auf demselben Gerät; Speicher erst nach hash-gesichertem Purge frei) und `deletion_sync` (`deleteFiles=false`, nur Metadaten-/Anfrage-`recovery_log`). **Ungetestete/ausgeschlossene Punkte stehen ehrlich in [ARCHITECTURE.md](ARCHITECTURE.md).** Zuerst in einer isolierten Testumgebung mit synthetischen Medien testen, Dry-run aktiv lassen und niemals echte Secrets oder ausgefüllte `.env`-Dateien committen.

> **Sprachhinweis:** Englisch (`README.md`) bleibt die primäre Dokumentation und der Standardwert des Installers (`--lang en`). Alle maschinenlesbaren `--json`-Ausgaben, Schema-IDs, Flags und Sicherheitsgates bleiben in beiden Sprachen unverändert.

Modularer, hardwareunabhängiger, standardmäßig sicherer Docker-Compose- und Betriebs-Blueprint für einen selbstgehosteten Medienserver sowie optionale, rechtmäßig autorisierte Medienverwaltungs-Workflows (einschließlich selbst konfigurierter, rechtmäßiger Usenet-Setups).

> [!IMPORTANT]
> Dieses Repository enthält **keine Produktionszugangsdaten, keine vorkonfigurierten Provider oder Indexer, keine echten Medientitel, keine urheberrechtlich geschützten Downloads und keine private Host-Topologie**. Alle optionalen Integrationen starten leer und deaktiviert; alle Beispiele und Testdaten sind synthetisch. **Ausschließlich für eigene oder rechtmäßig erworbene/autorisierte Medien (`lawfully obtained/authorized media`).**

## Schneller Einstieg

1. **Geführten Linux-Installer starten (Dry-run standardmäßig; Englisch ist Standard, `--lang de` für Deutsch; keine Secrets abgefragt, keine Remote-Skripte):**
   ```bash
   # Deutsch (interaktiv)
   python3 scripts/install.py --lang de

   # Englisch (Standard, interaktiv)
   python3 scripts/install.py

   # Nicht-interaktive Vorschau & versioniertes Schema (für späteres Web-Dashboard)
   python3 scripts/install.py --lang de --list-options
   python3 scripts/install.py --plan --json
   ```
   Der leichtgewichtige Helfer `python3 scripts/setup_wizard.py` und die manuelle Einrichtung bleiben vollständig erhalten (siehe [QUICKSTART.md](QUICKSTART.md)). Nach dem Start und lokalem Eintragen der API-Keys in `.env` lässt sich die lokale Radarr/Sonarr-Verdrahtung mit `python3 scripts/bootstrap_stack.py --loopback --dry-run` prüfen (`--apply` als Opt-in). Weitere Details zu Verdrahtung, Speicherlayout, LAN-/Caddy-Proxy, Recyclarr-Skeletten und Upgrade/Rollback stehen in [FIRST_RUN.md](FIRST_RUN.md). Optionale datenschutzsichere KI-Einrichtungshilfe ohne Geheimnisse: [AI_SETUP.md](AI_SETUP.md).
2. **Tests und Compose-Konfiguration validieren:**
   ```bash
   ./scripts/run_tests.sh
   docker compose config >/dev/null
   ```
3. **Lokale Verzeichnisse und Mount-Canary vorbereiten (`MEDIA_DIR` muss bei aktivem Separate-Device-Guard gemountet sein):**
   ```bash
   ./scripts/setup_host.sh --dry-run
   # Verzeichnisse erstellen und .mount_ok auf dem gemounteten Medienspeicher anlegen (siehe QUICKSTART.md)
   ```
4. **Minimalkern starten (nur Jellyfin auf `127.0.0.1:8096`, Medien read-only):**
   ```bash
   docker compose up -d
   ```
5. **Optionale Profile nur bei Bedarf aktivieren:**
   ```bash
   docker compose \
     --profile media-management \
     --profile usenet \
     --profile automation \
     --profile monitoring \
     up -d
   ```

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
| Lokale API-Verdrahtung (`bootstrap_stack.py`) | Implementiert (stdlib) | `scripts/bootstrap_stack.py` | Dry-run-Standard; berührt keine Indexer/Usenet-Server, keine Key-Ausgabe |
| Modularer Automations-Daemon (`media-sync`) | Implementiert (stdlib) | `--profile automation` / `scripts/media_sync.py` | **Dry-run & nur Vorschläge**; alle aktiven Tasks standardmäßig `false` |
| 14 opt-in Automations-Task-Loops | Implementiert (stdlib) | `scripts/toolkit/sync_tasks.py`, `scripts/toolkit/sync_collections.py` | `MEDIA_SYNC_ENABLE_*=false`; Änderungen erfordern Triple-Opt-in + Fail-closed-Guards |
| Optionaler Jellyfin-Branding/CSS-Konfigurator | Implementiert (opt-in) | `scripts/jellyfin_config.py`, `templates/jellyfin/` | Dry-run-Standard; CSS-Sicherheitscheck; `plan_sha256` + `0600`-Snapshot |
| Automatische 3-Stufen-Dauerlöschung (ohne Quarantäne-Wartezeit) | Implementiert (opt-in) | `scripts/toolkit/sync_auto_retention.py` | AUS; erfordert `ENABLE_AUTO_RETENTION` + `CONFIRM_IRREVERSIBLE` + `RETENTION_DELETE_ENABLED` + `DRY_RUN=false` + `--apply` |
| Staffel-Retention (Vorschläge + umkehrbare Quarantäne) | Implementiert (opt-in) | `scripts/toolkit/sync_retention.py`, `scripts/toolkit/sync_season_quarantine.py`, `scripts/season_quarantine.py` | Beides `false`; Verschiebung auf demselben Gerät (Speicher erst nach hash-gesichertem Purge frei) |
| Live-Discord-Fortschrittskarten (Edit-in-Place) | Implementiert (opt-in) | `scripts/toolkit/sync_live_cards.py` | `MEDIA_SYNC_LIVE_CARDS_ENABLED=false`; `minimize_data=true`, ohne Redirects, Host-Allowlist |
| Expliziter Jellyfin-Benutzerzugriffs-Sync | Implementiert (opt-in) | `scripts/toolkit/sync_access.py` / `templates/media-sync/access-map.example.json` | `MEDIA_SYNC_ENABLE_ACCESS_SYNC=false`; `plan_sha256` + Pre-Write-Snapshot |
| Lokales Read-only Web-Control-Panel (Phase 1, nur Planung) | Implementiert (stdlib, ohne CDN) | `scripts/web_panel.py`, `scripts/web_panel_static/` | Nur Loopback `127.0.0.1:8787`; Token + `HttpOnly`/`SameSite=Strict` + CSRF + Host/Origin-Checks; keine Apply-/Start-/Shell-/Docker-Socket-Routen |
| Geführter Linux-Installer & JSON-Schema/Engine | Implementiert (stdlib) | `scripts/install.py`, `scripts/toolkit/installer_core.py`, `scripts/toolkit/installer_schema.json`, `scripts/toolkit/installer_i18n.py` | Dry-run-Standard; DE/EN (`--lang en\|de`, EN Standard, kanonisches JSON); optionales `--start-stack` (Standard NEIN); keine Secrets gespeichert/geloggt |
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
- **Reine Python-Standardbibliothek:** Alle Hilfsskripte, `install.py`, `media_sync.py` und `setup_wizard.py` benötigen keine Dritt-Pakete.

## Häufige Befehle

```bash
# Optionales lokales Read-only Web-Control-Panel (nur 127.0.0.1:8787)
python3 scripts/web_panel.py

# Mock-Ereignisse & Fortschrittskarten (keine Netzwerk-/Dateisystemänderungen)
python3 scripts/media_sync.py --mock-demo

# media-sync-Umgebungskonfiguration prüfen (read-only)
python3 scripts/media_sync.py --config-check

# Einen read-only media-sync-Zyklus ausführen
python3 scripts/media_sync.py --once --dry-run

# Isolierte Unit-, Integrations- und Compose-Tests
./scripts/run_tests.sh

# Read-only Health-Check, Medien-Audit & einzelne EBML-Prüfung
python3 scripts/healthcheck.py --data-dir ./runtime/data --media-dir ./runtime/media --jellyfin-url http://127.0.0.1:8096
python3 scripts/media_audit.py /pfad/zu/eigenen-medien --type movie --probe
python3 scripts/media_integrity_guard.py check-file /pfad/zu/video.mkv --json

# SQLite-konsistente Backup- & sichere Restore-Vorschauen
./scripts/backup_configs.sh --dry-run
./scripts/restore_from_backup.sh --dry-run /pfad/zu/backup.tar.gz

# Read-only Container-Update-Bericht & Docker-Wartungs-Dry-run
python3 scripts/container_update_report.py --dry-run
./scripts/docker_maintenance.sh --dry-run
```

## Dokumentation

| Datei | Inhalt |
| :--- | :--- |
| [README.md](README.md) | Englische Haupt-README (primäre Dokumentation) |
| [QUICKSTART.md](QUICKSTART.md) | Installer, Wizard & manuelles Setup, Mount-Guard, Profile, Upstream-Links |
| [FIRST_RUN.md](FIRST_RUN.md) | Dienstverdrahtung, Single-/Two-Tier-Speicher, LAN/Proxy, Integritäts-Hooks, Upgrade/Rollback |
| [AI_SETUP.md](AI_SETUP.md) | Optionaler datenschutzsicherer KI-Setup-Prompt ohne Secrets |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Systemarchitektur, `media-sync`-Module, Speichermodell, Paritätsmatrix |
| [SECURITY.md](SECURITY.md) | Bedrohungsmodell, Loopback-Defaults, Risiken optionaler Profile |
| [BACKUP_RESTORE.md](BACKUP_RESTORE.md) | Konsistentes SQLite-Backup/Restore, Tar-Slip-/Symlink-Guards, optionales verschlüsseltes `rclone` |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | Referenzierte (nicht gebündelte) Upstream-Projekte & offizielle Doku-Links |
| [LICENSE](LICENSE) | MIT-Lizenz (`Copyright (c) 2026 NeroDev04`) |

## Ehrliche Grenzen & geprüfter Stand

- **Verifiziert in CI / dieser Umgebung:** Linux `x86_64`, Python `3.12` (nur Stdlib), GNU Bash `5.2`, Docker Compose `v2.40+`; **150/150** isolierte Tests (inkl. Sicherheits-/Paritäts-/API-Tests für das lokale Read-only-Web-Control-Panel, DE/EN-Installer-Parität, geführtem Installer, optionalem `--start-stack`, EBML-Integritätsschutz & SABnzbd-/ARR-Hooks, automatischer 3-Stufen-Retention, umkehrbarer Staffel-Quarantäne, Daemon-Shutdown-Restore, SABnzbd-5.x-Regressionstests, Jellyfin-12-Polling und In-Process-HTTP-Vertragstests — **keine** Live-Upstream-Mutationen für rein vertragstestbasierte Tasks); ShellCheck (`--severity=error`); Compose-Validierung über Basis + **13 Profile / 20 Dienste + 5 Overlays**; gehärtete `media-sync`-Builds; Clean-Host **Single-Tier & Two-Tier E2E**; **Optional-Profiles-E2E**; **Live-Local-API-E2E** (inkl. Recyclarr `v9.1.0 sync --preview`).
- **Grenzen des Web-Control-Panels (Phase 1) & nächste Etappe:** `scripts/web_panel.py` ist bewusst read-only / plan-only (keine Apply-, Start-, Stop-, Delete-, Update-, Shell- oder rohen Docker-Socket-Endpunkte). Lokal autorisiertes Apply/Start sowie eine optionale API-Verdrahtung über `scripts/bootstrap_stack.py` sind als spätere Etappe geplant und **noch nicht** aktiv. Ein visueller Browser-Durchlauf (Chrome/Chromium) sollte auf einem Desktop-Browser geprüft werden, da in dieser Headless-Umgebung kein Browser-Binary verfügbar ist.
- **Nicht laufzeitverifiziert / ausgeschlossen:** `beszel-agent` (benötigt Hub-Key/Token), `remote-cloudflare`, `remote-tailscale`, externes Caddy-ACME/Let's-Encrypt-TLS, Live-Discord-Webhooks, Live-Upstream-Mutationen für `*arr`-Import/Löschung, Seerr, Maintainerr, `sab_queue_control`-Purges, vollständige Live-Sonarr-Quarantäne (nur Contract/Hybrid getestet), `arm64`/`aarch64`, macOS/Windows/Podman, Hardware-GPU-Overlays, `cpu_thermal_limit.py` auf echten Sensoren, `host_maintenance.py --apply` mit echtem `apt`, echte Usenet-Provider/Indexer, echte Downloads, echte `*arr`-Löschungen, eigene Branding-Themes/Banner, Binär-Patches, private `ScheduledTasks/*.js`, Seerr-Rollen-Sync, blindes `usenet_cleanup.emergency()` und proprietäres Client-Homescreen-YAML. Hinweis: `recovery_log` dient nur der Metadaten-/Anfrage-Wiederherstellung (`deleteFiles=false`); echte umkehrbare Dateiquarantäne bietet nur `sync_season_quarantine.py` / `scripts/season_quarantine.py`.
- `scripts/backup_configs.sh` nutzt GNU-`tar`-Optionen (`--transform`, `--warning=no-file-changed`).
- `templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example` verändert ein Binary im `linuxserver/jellyfin`-Container und muss nach jedem Image-Update neu geprüft werden.
- Vor der Einrichtung von Usenet-Providern, Indexern, Qualitätsprofilen oder Anfrage-Workflows sollte stets die offizielle Upstream-Dokumentation konsultiert werden.
