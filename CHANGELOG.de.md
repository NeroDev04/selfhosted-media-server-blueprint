# Änderungsprotokoll (Changelog)

[English](CHANGELOG.md) | Deutsch | [← Zurück zur README](README.de.md)

Alle wesentlichen öffentlichen Änderungen am **Self-Hosted Media Server Blueprint** sind hier dokumentiert. Alle Releases sind **öffentliche Vorabversionen (Beta)** — keine stabilen Produktions-Releases.

> [!IMPORTANT]
> **Ausschließlich für eigene oder rechtmäßig erworbene/autorisierte Medien (`lawfully obtained/authorized media`).** Keine Zugangsdaten, keine vorkonfigurierten Provider oder Indexer, keine echten Medien und keine private Host-Topologie. Starte in einer isolierten Testumgebung mit synthetischen Medien und lasse Dry-run-/Default-off-Sicherheitsgates aktiv.

---

## `v0.4.0-beta.1` (Pre-release — 2026-12-27)

**Status:** Öffentliche Beta-Vorabversion (**nicht** `latest` / stable; kein Produktionsversprechen)
**Vergleichsbereich:** [`v0.3.0-beta.1...0e7117e`](https://github.com/NeroDev04/selfhosted-media-server-blueprint/compare/v0.3.0-beta.1...0e7117ee1f4caa26270ecf9998dcab4b0e46ada5) (17 gemergte PRs, `#10`–`#26`; `58 files changed, 20579 insertions(+), 194 deletions(-)`)

### Highlights

- **Geführter DE/EN-Linux-Installer (`#12`, `#13`, `#14`):** Interaktives und nicht-interaktives `scripts/install.py` auf Basis des versionierten `installer_schema.json` (`1.0.0`), der reinen Stdlib-Engine `installer_core.py` und zentraler DE/EN-Kataloge (`--lang en|de`, EN Standard, kanonisches JSON). Dry-run-Standard, `0600`-`.env`/State unter Erhalt lokaler Secrets sowie separates Default-NEIN-Opt-in `--start-stack`.
- **Read-only-Doctor & atomares Recovery-Journal (`#18` — Roadmap `#1` + `#7`):** `scripts/install.py --doctor [--lang en|de] [--json]` (Exitcodes `0` healthy, `1` unhealthy/inconsistent, `2` incomplete, `3` unknown/not_installed) mit strikter HTTP-Probe-Semantik ohne falsche Port-Konflikte, gekoppelt an atomares `0600`-`<state>.recovery.json`, exklusives `fcntl.flock` und explizites `--resume`.
- **Lokales Loopback-Web-Control-Panel (`#15`, `#20`, `#21`, `#22`, `#23` — Roadmap `#3` + `#4`):** Reine Stdlib-UI ohne CDNs (`scripts/web_panel.py`, `scripts/web_panel_static/`), strikt an `127.0.0.1` / `::1` gebunden, kein CORS, Token + `HttpOnly; SameSite=Strict` + CSRF + strikte `Host`/`Origin`/CSP. **Standardmäßig strikt read-only / plan-only / Bootstrap-Vorschau-only (`404` auf ändernden Routen).** Erst das CLI-Flag `--enable-apply` erlaubt zweistufiges nonce- & `plan_sha256`-gebundenes lokales Apply, separaten readiness-geprüften Start und `bootstrap_stack.py`-v2-API-Verdrahtung (Key-Discovery nur im RAM, `.env` unverändert, `0` Indexer, Seerr/Bazarr manuell geführt) — weiterhin keine Stop-, Down-, Prune-, Update-, Shell- oder Docker-Socket-Endpunkte.
- **Idempotente API-Verdrahtung v2 (`#19` — Roadmap `#2`):** `scripts/bootstrap_stack.py` v2 ergänzt `O_NOFOLLOW`-geprüftes, besitz-/größenbegrenztes `--discover-keys` (XML ohne DTD/Entities, manuelle `.env` gewinnt), Prowlarr→Radarr/Sonarr-App-Links (**0 Indexer**, **0 Usenet-Server**), Proxy-freie SSRF-/Redirect-Guards, Recovery-Gate und geführte manuelle Hinweise für Seerr und Bazarr.
- **Kontrollierte digest-gepinnte CLI-Updates (`#25` — Roadmap `#5`):** CLI-only `scripts/update_stack.py` (Dry-run-Standard, keine Web-Panel-Route) erzwingt unveränderliche `repo[:tag]@sha256:<64hex>`-Ziele oder `--diun-pending`, exklusives Lock + Recovery-/Symlink-Gates, fail-closed Stream-/Queue-/Import-Prüfungen, verifiziertes `backup_configs.sh`- & `0600`-`.env`-Backup, sequentielles `--no-deps --pull never`-Recreate bei Erhalt der Geschwistercontainer, strikte Health-/HTTP-Probes, erhaltenes Altimage und DE/EN-Rollback-Anleitung.
- **Opt-in Storage-Ausfall-Scan-Guard (`#26` — Roadmap `#6`):** `scripts/toolkit/scan_guard.py` (Standard AUS: `MEDIA_SYNC_ENABLE_SCAN_GUARD=false`) ergänzt Read-only-`StorageGuard.snapshot_identity()` (`O_NOFOLLOW`, `st_dev`/`st_ino`/128-Byte-Canary-Hash, `EIO`/`ESTALE`-`scandir`-Probe, `extra_paths`), atomaren `0600`-Status in `media_sync_state.json`, manuellen Bestätigungs-Hash bei Identitätswechsel, Stabilisierungs-Hysterese (`MEDIA_SYNC_SCAN_GUARD_STABLE_CYCLES=3`), deduplizierte Opt-in-Alerts, Read-only-Doctor-Status sowie optionale live-verifizierte reversible Pause/Wiederherstellung der Jellyfin-12-`RefreshLibrary`-Task-Trigger (`MEDIA_SYNC_SCAN_GUARD_PAUSE_JELLYFIN_TASK=false`).
- **Opt-in EBML-Integritätsschutz & Hooks (`#11`):** Nicht-destruktive Stdlib-EBML-Header-Prüfung (`compose/integrity-hooks.yml`, `scripts/media_integrity_guard.py`, `scripts/sab_integrity_hook.py`, `scripts/arr_post_import_hook.sh`; standardmäßig AUS, nicht in Basis-Compose gemountet; `unclear` Exit `0`).
- **Diun- & Backup/Restore-Härtung (`#10`):** `diun` ans Default-Netzwerk angebunden, DB-Symlinks im Backup übersprungen und leere Backup-Snapshots abgewiesen.
- **Dokumentation & Teststabilität (`#16`, `#17`, `#22`, `#23`, `#24`):** Produktseiten-`README.md` / `README.de.md`, ausgelagerte `FEATURES.md` / `FEATURES.de.md`, öffentliche `ROADMAP.md` / `ROADMAP.de.md`, `setup_host.sh --create-canary` Dual-Pfad + Deduplizierung + Schutz vor Fallback-Canaries, präzisierte Rootless-Docker-Doku, UI-/i18n-Feinschliff (`/favicon.ico` `204`, scrollbare mobile Bootstrap-Tabelle, Live-DE/EN-Übersetzung) sowie stabilisierter Jellyfin-12-`BoxSet`-Timing-Test in `tests/live_e2e_harness.py`.

### Alle gemergten PRs seit `v0.3.0-beta.1`

- **#10** (`fd49720`) — `fix(updates,backup): fix diun registry networking and harden backup/restore guards`
- **#11** (`bf65951`) — `feat(integrity): add opt-in stdlib EBML integrity guard and hooks overlay`
- **#12** (`54fb64a`) — `feat(installer): add guided Linux installer with versioned schema and pure core engine`
- **#13** (`3e92622`) — `feat(installer): add opt-in readiness-gated stack start (default off)`
- **#14** (`ea99a79`) — `feat(i18n): add README.de.md and DE/EN language support for installer CLI`
- **#15** (`19153cf`) — `feat: add loopback-only read-only local Web Control Panel (Phase 1)`
- **#16** (`1471ec2`) — `docs: restructure READMEs as product pages and extract FEATURES reference`
- **#17** (`b4e54a0`) — `docs: publish prioritized EN/DE development roadmap`
- **#18** (`c28a39b`) — `feat(installer): add read-only doctor CLI and atomic 0600 apply recovery`
- **#19** (`c22bd22`) — `feat(bootstrap): add v2 safe key discovery, Prowlarr links, and SSRF guards`
- **#20** (`2f64047`) — `feat(web-panel): add opt-in locally authorized apply & start (#3)`
- **#21** (`940c8ee`) — `feat(web-panel): integrate bootstrap_stack v2 preview & gated apply (#4)`
- **#22** (`6af6012`) — `fix: address ARM64 rootless Docker & desktop/mobile browser E2E findings`
- **#23** (`9121686`) — `fix(web-panel,i18n,docs): polish mobile table, live DE/EN state, favicon, and rootless docs`
- **#24** (`fea7197`) — `test(e2e): settle Jellyfin 12 scan tasks around BoxSet create/delete`
- **#25** (`f378434`) — `feat(update): add controlled digest-pinned CLI updater scripts/update_stack.py (#5)`
- **#26** (`0e7117e`) — `feat(media-sync,doctor): add opt-in storage-outage scan guard (#6)`

### Upgrade-Hinweise (von `v0.3.0-beta.1`)

1. **Zuerst Backup erstellen:** `./scripts/backup_configs.sh` ausführen (und die lokale `.env` separat mit Modus `0600` sichern; `.env` ist standardmäßig vom Archiv ausgeschlossen).
2. **Stand holen & prüfen:** Checkout sauber aktualisieren und neue optionale Variablen in `.env.example` prüfen (bestehende `.env`-Werte werden niemals automatisch überschrieben).
3. **Vor dem Neustart validieren:** `./scripts/run_tests.sh`, `docker compose config --quiet` und `python3 scripts/install.py --lang de --doctor` ausführen.
4. **Sichere Defaults bleiben unverändert:** Keine riskante Option wird automatisch aktiviert — alles Neue startet **AUS / Dry-run**:
   - `scripts/web_panel.py` bleibt ohne explizites `--enable-apply` read-only / plan-only / Bootstrap-Vorschau-only.
   - `scripts/install.py --start-stack` steht standardmäßig auf **NEIN**.
   - `MEDIA_SYNC_ENABLE_SCAN_GUARD=false`, `MEDIA_SYNC_SCAN_GUARD_PAUSE_JELLYFIN_TASK=false`, `MEDIA_SYNC_SCAN_GUARD_ALERTS_ENABLED=false`.
   - `compose/integrity-hooks.yml` wird nicht in der Basis-`docker-compose.yml` eingebunden.
   - `scripts/update_stack.py` arbeitet standardmäßig im `--dry-run` und ausschließlich per CLI.
   - `MEDIA_SYNC_DRY_RUN=true`, `MEDIA_SYNC_ENABLE_AUTO_RETENTION=false`, `MEDIA_SYNC_RETENTION_DELETE_ENABLED=false` und `MEDIA_SYNC_ENABLE_SEASON_QUARANTINE=false` bleiben unverändert.
5. **Kontrollierte Container-Updates (optional):** Erst im Dry-run prüfen (`python3 scripts/update_stack.py --services <svc> --target <svc>=<repo>:<tag>@sha256:<digest> --lang de`), erst nach geprüftem Plan und Backup mit `--apply --confirm-plan <PLAN_SHA256>` anwenden. Nach Upstream-DB-Migrationen SQLite-Datenbanken niemals blind downgraden.

### Getestete Pfade

- **Unit-, Integrations- & Statiktests (Linux `x86_64`, Python `3.12` Stdlib, GNU Bash `5.2`):** **179/179** isolierte Tests (`./scripts/run_tests.sh`), Compose-Validierung (Basis + 13 Profile / 20 Dienste + 5 Overlays), ShellCheck (`--severity=error`), CodeQL (`actions`, `python`, `javascript-typescript`).
- **Container- & E2E-Workflows:**
  - Gehärtete `media-sync`-Builds (`INSTALL_FFMPEG=false` und `true`).
  - `web-panel-apply-e2e`: isoliertes minimales Compose-Apply+Start via `--enable-apply` (`0600`-Dateien, nur `jellyfin` gestartet, keine Token-Leaks).
  - `update-stack-e2e`: realer isolierter Container-Dry-run, gesundes digest-gepinntes Update, verifiziertes SQLite-Backup, Erhalt von Geschwistercontainern und absichtliches HTTP-503-Health-Failure-Rollback.
  - `Clean-Host E2E Smoke Test`: Single-Tier (Live-SQLite-Backup/Restore) und Two-Tier (separates ext4-Loopback-Mount-Guard).
  - `Optional Profiles E2E`: `bazarr`, `seerr`, `maintainerr` (`:ro`), lokaler `caddy`-Proxy-Check (ohne ACME), `socket-proxy` GET-only (`405`), `beszel`, `dozzle`, `diun`, `autoheal`, `code-server` und `recyclarr:9.1.0`-CLI-Smoke.
  - `Live API Bootstrap & media-sync E2E`: `bootstrap_stack.py` v2 + Web-Panel-Bootstrap-Vorschau/Apply/Re-Check gegen gepinnte Prowlarr/Radarr/Sonarr (`0` Indexer, `.env` unverändert), Jellyfin-12-Readiness/`access_sync`/Branding/`user_watch_items`/`BoxSet`-Entfernung + Live-`RefreshLibrary`-Trigger-Pause/Wiederherstellung, SABnzbd-5.2.0-Tuning/Throttling/`pause`/`resume`/`queue_control`-Dry-run, Radarr-Reads, hybride Real-FS-Staffel-Quarantäne/Restore, Auto-Retention-Fail-closed-Check und Recyclarr `v9.1.0 sync --preview`.
- **Separate manuelle ARM64-/Browser-Prüfung (außerhalb CI):** Ubuntu 26.04.1 ARM64, Rootless Docker `29.10.2`, Desktop (`1280×800`) & Mobil (`390×844`) — PR-#22-Nachtest (Dual-Canaries, 6 gesunde native Container, `doctor` Exit `0`, fail-closed Rootless-Discovery-Warnungen, manueller `SABnzbd`-`host_whitelist`-/Kategorien-Flow) sowie Nachtest nach PR #23 (`9121686`: UI-/i18n-Feinschliff **8/8 PASS**, keine Konsolenfehler oder Secret-Treffer).

### Bekannte ehrliche Grenzen

- **Öffentliche Beta (Vorabversion):** Kein stabiles Produktions-Release und kein Produktionsversprechen; zuerst in einer isolierten Testumgebung mit synthetischen Daten prüfen.
- **Rootless Docker:** Container-`PUID > 0` wird in `/etc/subuid` abgebildet (gemessen `st_uid=524788` bei `PUID=501`). Key-Discovery bleibt fail-closed (`EACCES` / unerwarteter Besitzer), und vom Host angelegte Media-Root-Ordner können bei `*arr`-Schreibvorgängen `HTTP 400` liefern. `docker unshare` existiert in der Docker-CLI nicht (`podman unshare` ist Podman-exklusiv). **Standard-Rootful-Docker bleibt der empfohlene Standard.** Details: [FIRST_RUN.md](FIRST_RUN.md#9-rootless-docker-notes--upstream-log-hygiene).
- **Jellyfin manuell:** Die initiale Jellyfin-Owner-/Bibliothekseinrichtung (und ein ggf. manuell in `.env` eingetragener API-Key) bleiben manuell; die optionale `RefreshLibrary`-Trigger-Pause in `scan_guard.py` erfordert einen gültigen Jellyfin-API-Key und explizites Opt-in.
- **Bazarr & Seerr:** Liefern in `bootstrap_stack.py` v2 und im Web-Panel bewusst nur geführte manuelle Schritte (`manual_step_required`) — keine ungeprüften automatischen API-Mutationen.
- **Kontrollierte Updates nur per CLI:** `scripts/update_stack.py` ist bewusst nicht im Web-Control-Panel freigegeben; keine `:latest`-Tags, keine automatischen DB-Downgrades und kein blindes `docker image prune`.
- **Grenzen des Scan-Guards:** Kontrolliert nicht Jellyfins Echtzeit-`LibraryMonitor` (`inotify`), manuell in der UI ausgelöste Scans oder interne geplante `*arr`-Disk-Rescans (Radarr/Sonarr bieten keine sichere per-Task-Trigger-Pause analog zu Jellyfin). Blockiert werden aber alle von Blueprint ausgelösten Scans, Refreshes, Imports, Löschungen, Backlog-Suchen und Maintainerr-/Retention-Mutationen fail-closed, ohne Fallback-Canaries oder -Ordner anzulegen.
- **Upstream-Log-Hygiene:** Einzelne Upstream-`*arr`-Versionen (beobachtet bei Sonarr `4.0.20`) können bei HTTP-Fehlern `apikey`-Query-Parameter ungeschwärzt in Container-Logs schreiben — Container-Logs vertraulich behandeln.
- **Nicht CI-verifiziert / ausgeschlossen:** `arm64`/`aarch64`-CI-Runner, macOS/Windows/Podman, CI-Browser-Binary (automatisierte synthetische Screenshots/Browser-E2E bleiben unter Roadmap `#8` geplant), Clean-Host-Installer-E2E-Workflow, Hardware-GPU-Overlays, `beszel-agent`, `remote-cloudflare`, `remote-tailscale`, externes Caddy-ACME-TLS, Live-Discord-Webhooks, destruktive Live-`*arr`-`auto_retention`-Löschungen, Live-Upstream-Mutationen für rein vertragstestbasierte `media-sync`-Tasks, `cpu_thermal_limit.py` auf echten Sensoren, `host_maintenance.py --apply` mit echtem `apt`, echte Usenet-Provider/Indexer sowie urheberrechtlich geschützte Downloads.
- **Gemessene ARM64-`compact`-Reserve:** Bazarr-Idle-RSS lag bei `~187.6–241 / 256 MiB` (als Messung dokumentiert, Limit nicht willkürlich geändert).

---

## Frühere Vorabversionen

- [`v0.3.0-beta.1`](https://github.com/NeroDev04/selfhosted-media-server-blueprint/releases/tag/v0.3.0-beta.1) — Feature-Parity-Meilenstein (`auto_retention`, umkehrbare `season_quarantine`, Trennung von `deletion_sync`, Security-Review-Fixes, 94 automatisierte Tests).
- [`v0.2.0-beta.1` – `v0.2.0-beta.8`](https://github.com/NeroDev04/selfhosted-media-server-blueprint/releases) — Erste öffentliche Beta, Compose-Profile, CI, Clean-Host-E2E, Optional-Profiles-E2E und Live-Local-API-E2E-Grundlage.
