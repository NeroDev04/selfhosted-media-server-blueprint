# Änderungsprotokoll (Changelog)

[English](CHANGELOG.md) | Deutsch | [← Zurück zur README](README.de.md)

Alle wesentlichen öffentlichen Änderungen am **Self-Hosted Media Server Blueprint** sind hier dokumentiert. Alle Releases sind **öffentliche Vorabversionen (Beta)** — keine stabilen Produktions-Releases.

> [!IMPORTANT]
> **Ausschließlich für eigene oder rechtmäßig erworbene/autorisierte Medien (`lawfully obtained/authorized media`).** Keine Zugangsdaten, keine vorkonfigurierten Provider oder Indexer, keine echten Medien und keine private Host-Topologie. Starte in einer isolierten Testumgebung mit synthetischen Medien und lasse Dry-run-/Default-off-Sicherheitsgates aktiv.

---

## Unveröffentlicht (seit `v0.4.0-beta.2`)

- **Härtung & Resilienz (`#85`):** Neutrales portables `${<SVC>_OOM_SCORE_ADJ:-0}` auf allen 20 Diensten + Thermal-Overlay (Rootful-Empfehlungswerte kommentiert in `.env.example`, keine Zusatzrechte), begrenzte persistente `pending_alerts`-Retry-Queue in `media_integrity_guard.py watch` (`0600`+`fsync`), lockfreies `media_sync.py --once --dry-run` + Heartbeat-`fsync` sowie `BACKUP_DEV`/`CONFIG_DEV`/`DATA_DEV != MIRROR_DEV`-Guard und `MIN_SQLITE_DBS=0`-Warnung in `backup_configs.sh`.
- **Architekturentscheidungen, Retention & Runtime-Hygiene (`#86`, `#87`):** Ungenutztes `SSD_EMERGENCY_FREE_GB` entfernt/deprecated (nicht-fatale `--config-check`-Warnung), `build_panorama_embed_payload()` als Read-only-Preview-Helper dokumentiert, `sab_queue_control` (`active_target_nzos`, `series_aliases`, `episode_by_nzo`) und `sync_auto_retention` (`exhausted_alert` / Stage-1/2-Resume-Persistenz) gehärtet sowie `MissingItemTracker.prune()` in `MediaSyncRuntime.run_cycle()` verdrahtet.
- **Opt-in Erstsetup-Presets & Checklisten (`#88`):** `--delay-bypass-cf-score`, `--arr-remove-completed`, `--arr-remove-failed`, `--prowlarr-anime-categories`, `--sab-safety`, `--bazarr-defaults`, Jellyfin-Resume-/Metrik-Keys, Seerr-Least-Privilege-Checkliste, nicht ausführbares `templates/maintainerr/`-Referenzschema sowie Recyclarr-Naming-Koordination ergänzt.
- **Schema `1.1.0`, Web-Panel-Parität & Doku (`#89`):** `installer_schema.json` abwärtskompatibel auf `1.1.0` angehoben (`MEDIA_SYNC_LANG`, `NOTIFY_LANG`-Fallback, `MEDIA_SYNC_INSTALL_BANNERS`, `MEDIA_SYNC_LIVE_CARDS_MODE`, `MEDIA_SYNC_LIVE_CARDS_SHOW_REQUESTER`, `MEDIA_SYNC_LIVE_CARDS_SHOW_STORAGE`, `MEDIA_SYNC_LIVE_CARDS_POSTER_HOSTS`, `RECYCLARR_MEM_LIMIT`), `string`-Optionen im CLI- und Web-Wizard unterstützt, 21 `*_OOM_SCORE_ADJ`-Keys auf `EXPERT_COMPOSE_ONLY_ALLOWLIST` belassen, alle 14 Bootstrap-Opt-ins in `scripts/web_panel.py` gespiegelt, statischen Paritätstest `tests/test_wp4_parity.py` ergänzt, Playwright-Browser-E2E erweitert und EN/DE-Doku abgeglichen.
- **Supply-Chain-Pins, `diun`-Liveness & CodeQL `#17` (WP-5-Kandidat):** `python:3.12.16-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc` (geprüfter OCI-Index für `linux/amd64` + `linux/arm64`) in `compose/media-sync.Dockerfile`, `compose/thermal-linux-example.yml`, `.env.example`, CI und `tests/update_stack_e2e.sh` gepinnt; `diun --version` durch eingebautes `diun healthcheck` ersetzt (gRPC-/Scheduler-Liveness, keine Registry-Anfragen); BusyBox-`awk`-JSON-Backslash-Escaping in `scripts/diun_collect.sh` behoben (in `crazymax/diun:4.34.0` und `python:3.12.16-alpine` reproduziert); ReDoS-Regex in `scripts/bootstrap_stack.py` (`CONFIG_DIR ... is outside authorized root ...`) durch lineares O(n)-Parsing ersetzt. **Pillow-Sicherheitsupdate (`PR-SUP-01`, `2027-01-02`):** Optionales `requirements-banners.txt` von `pillow==13.0.0` auf `pillow==13.1.0` angehoben (geprüfte native `cp312`-`manylinux`/`musllinux`-Wheels & SHA-256-Hashes für `amd64` + `arm64`; behebt `ImageMath`-`I`-Mode-Division/Modulo durch `-1` über Upstream-Pillow-PR `#10641` für `CVE-2026-137940` / `GHSA-rr9w-vmjp-9cg9`). Stand `2027-01-02` nennt das GitHub-Advisory weiter `<= 13.0.0` mit `first_patched_version: null`; Dependabot `#1` wird nicht manuell dismissed.

---

## `v0.4.0-beta.2` (Pre-release — 2026-12-29)

**Status:** Öffentliche Beta-Vorabversion (**nicht** `latest` / stable; kein Produktionsversprechen)
**Vergleichsbereich:** [`v0.4.0-beta.1...c5bec7b`](https://github.com/NeroDev04/selfhosted-media-server-blueprint/compare/v0.4.0-beta.1...c5bec7b12d44a1cc196ab85cc4b802e2303002d0) (56 gemergte PRs, `#28`–`#83`; `119 files changed, 37462 insertions(+), 1512 deletions(-)`)

### Highlights

- **Backup- & Restore-Release-Blocker behoben (`#49`, `#50`, `#81`):** Erhält die Unterordner `compose/`, `scripts/` und `host/` (keine Abflachung ins Root, keine Kollision gleichnamiger `README.md`), ergänzt Phase-1-Symlink-/Typkonflikt-Guards, vermeidet `SIGPIPE` bei `rclone listremotes`, verifiziert Uploads vor Pruning und sichert/restauriert `requirements-banners.txt`, damit `docker compose build media-sync` direkt aus dem wiederhergestellten Baum funktioniert.
- **First-Run-Verdrahtung, Presets & Service-Checklisten (`#28`–`#32`, `#34`, `#77`–`#80`):** Opt-in konservative Presets für Radarr `7.x` / Sonarr `4.x` / SABnzbd `5.x` (`SAB`-Presets vor abhängigen `*arr`-Clients), optionaler Recyclarr-`9.x`-TRaSH-`trash_id`-Generator samt Feintuning (`--profile-variant`, `--audio-tier`, `--codec-pref`, `--exclude-dv-no-hdr`, `--naming jellyfin-id`, Standard `RECYCLARR_MEM_LIMIT=384m` + Doctor-Hinweis `<384m`), opt-in `--bazarr-link` / Web-Panel `bazarr_link` (0 Provider), Checklisten in `SERVICE_SETUP.de.md`/`SERVICE_SETUP.md`, `CONFIG_DIR`-Prioritätsfix unter `--authorized-data-root` sowie gemeinsame Port-Konflikt-/Namenskollisionsprüfung.
- **Jellyfin 12 Echtzeitüberwachung & Erstimport-Scan (`#51`, `#52`, `#53`):** Nutzt `Authorization: MediaBrowser Token=...`, ergänzt opt-in `EnableRealtimeMonitor=true` + Read-only-Doctor-Check und führt den einmaligen `MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN=true` nach dem ersten realen Import in eine leere lokale Bibliothek ein (in Compose durchgereicht; Dry-run erzeugt keine State-Datei).
- **Retention-, Healing-, Import-, Cleanup- & Paritäts-Härtung (`#44`–`#48`, `#54`–`#66`, `#68`–`#75`):** Schließt P0–P2-Paritätsbefunde u. a. bei Maintainerr `3.34.0` inkl. 0-Rule-Group-Exclusions (Legacy-Löschpfad entfernt), strikten Seerr-ID-/Request-Guards, monotonen Task-Cadences & persistenten Alert-Retries, Import-/Orphan-/Qualitäts-Priorisierung, fail-closed Behalten unklarer SABnzbd-Slots ohne Herkunftsnachweis, strikten `*arr`-Tag-IDs, `HTTPError.close()`, No-Proxy-/No-Redirect-Defaults, `MEDIA_SYNC_LANG` sowie DE/EN-Blockern und echtem Flock-Test in `update_stack.py`.
- **Discord-Kartenstile & optionale Cinema-Banner (`#33`, `#37`–`#43`, `#69`–`#71`):** `DISCORD_CARD_STYLE=modern|classic` (`modern` Standard), gruppierte Pipeline-Karten, generische `960×200`-Speicherbanner und sekundäre Lockout-/Orphan-Hinweise sowie strikt optionales `MEDIA_SYNC_INSTALL_BANNERS=false` (`pillow==13.0.0`, `attachment://hero.png`, `keep_hero` ohne Re-Render/Re-Upload, SSRF-/5-MiB-/12-MP-Schutz, `400`/`413`-Textfallback).
- **Compose-Härtung (`#76`):** Least-Privilege-Defaults für `dozzle`, `caddy` und `autoheal` (inkl. `caddy` in der Beispiel-Wartungsrichtlinie).
- **Native Dual-Arch-CI, visueller Browser-E2E & Clean-Host-Installer-E2E (`#35`, `#36`, `#67`, `#82`, `#83`):** Native `ubuntu-24.04`- (`amd64`) & `ubuntu-24.04-arm`- (`arm64`) Matrizen (alle 21 gepinnten Image-Manifeste geprüft), **404/404** Tests mit **0 Skips in CI** (Pillow/`ffmpeg`/`ffprobe`/Noto nur in CI installiert), Playwright-Browser-E2E (`e2e-visual-browser.yml`), aktualisierte DE/EN-Doku & `AI_SETUP.md` sowie der neue Clean-Host-Job `e2e-installer` in `e2e-clean-host.yml`.

### Upgrade-Hinweise (von `v0.4.0-beta.1`)

1. **Zuerst Backup erstellen:** `./scripts/backup_configs.sh` ausführen und die lokale `.env` separat mit Modus `0600` sichern (`.env` ist standardmäßig vom Archiv ausgeschlossen). Ältere Archive vor PR `#81` ohne `requirements-banners.txt` lassen sich weiter wiederherstellen — vor einem `media-sync`-Rebuild aus so einem Archiv `requirements-banners.txt` aus der **genau passenden Repo-Version/Commit** nach `TARGET_DIR` kopieren.
2. **Stand holen & prüfen:** Checkout sauber aktualisieren und `.env.example` auf neue optionale Schlüssel prüfen (bestehende `.env`-Werte werden niemals automatisch überschrieben). Falls deine `.env` noch `RECYCLARR_MEM_LIMIT=128m` setzt, manuell auf `384m` erhöhen (`install.py --doctor` warnt unter `384m`).
3. **`media-sync` frisch neu bauen (bei aktivem `automation`-Profil nötig):** `docker compose --profile automation build media-sync && docker compose --profile automation up -d --no-deps media-sync`, damit kein gecachtes älteres Image neue Module wie `sync_first_import_scan.py` vermisst.
4. **Vor dem Neustart übriger Dienste validieren:** `./scripts/run_tests.sh`, `docker compose config --quiet` und `python3 scripts/install.py --lang de --doctor`.
5. **Sichere Defaults bleiben unverändert:** Jede neue bzw. riskante Option startet **AUS / Dry-run**:
   - `compose/media-sync.Dockerfile` enthält kein `--apply`, daher hält `MEDIA_SYNC_DRY_RUN=false` allein bewusst Dry-run aktiv, bis `--apply` zusätzlich per lokalem Compose-Override übergeben wird (`command: ["python", "-u", "/app/media_sync.py", "--apply"]`; validiertes Beispiel in [FIRST_RUN.md](FIRST_RUN.md)).
   - Alle `MEDIA_SYNC_ENABLE_*`-Task-Loops (außer `MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN=true`, das Dry-run respektiert), `MEDIA_SYNC_RETENTION_DELETE_ENABLED=false`, `MEDIA_SYNC_ENABLE_AUTO_RETENTION=false`, `MEDIA_SYNC_ENABLE_SEASON_QUARANTINE=false`, `MEDIA_SYNC_ENABLE_SCAN_GUARD=false`, `MEDIA_SYNC_INSTALL_FFMPEG=false` und `MEDIA_SYNC_INSTALL_BANNERS=false` bleiben auf sicheren Standards.
   - `scripts/web_panel.py` bleibt ohne `--enable-apply` read-only / plan-only / Bootstrap-Vorschau-only; `--bazarr-link` / `bazarr_link` ist strikt opt-in (0 Provider); Seerr und Maintainerr bleiben geführte Checklisten.
   - Hinweis zu `recyclarr:9.1.0`: Bei DE-1080p können nach dem ersten `sync` `28` Quality Sizes pending bleiben; ein zweiter `sync` schließt sie auf `preview 0/0/0` ab (DE-4K erreichte sofort `0/0/0`).
6. **Kontrollierte Container-Updates (optional):** CLI-only per `python3 scripts/update_stack.py --services <svc> --target <svc>=<repo>:<tag>@sha256:<digest> --lang de` (Dry-run-Standard); SQLite-DBs nach Upstream-Migrationen niemals blind downgraden.

### Getestete Pfade

- **Unit-, Integrations- & Statiktests (nativ `amd64` + `arm64`, Python `3.12` Stdlib-Runtime, GNU Bash `5.2`, Docker Compose `v2.40+`):** **404/404** isolierte Tests mit **0 Skips in CI** (lokal ohne `ffmpeg`/`ffprobe` wird `test_real_ffprobe_sample_rejection` übersprungen), Compose-Validierung (Basis + 13 Profile / 20 Dienste + 5 Overlays), ShellCheck (`--severity=error`), CodeQL (`actions`, `python`, `javascript-typescript`).
- **Dual-Arch-CI-E2E-Workflows (`amd64` + `arm64`):**
  - `Clean-Host E2E Smoke Test`: `e2e-single-tier`, `e2e-two-tier` (separates ext4-Loopback) sowie **`e2e-installer`** (`tests/installer_clean_host_e2e.sh`: `--plan` 0 Writes, Schutzgates, plain `--apply --yes`, explizites Jellyfin-only-`--start-stack`, `--doctor`, idempotenter Secret-Erhalt, Abbruch/`--resume`, modulares `media-management,usenet,automation` + `integrity-hooks` mit synthetischen Keys & sauberem Teardown).
  - `CI`: `validate`, gehärtetes `container-smoke` (Stdlib, `INSTALL_FFMPEG=true`, `INSTALL_BANNERS=true`), `web-panel-apply-e2e`, `update-stack-e2e`.
  - `Optional Profiles E2E`: `bazarr`, `seerr`, `maintainerr` (`:ro`), lokales `caddy` (ohne ACME), interner GET-only `socket-proxy`, `beszel` + `beszel-agent`, `dozzle`, `diun`, Non-Root-`autoheal`, `code-server`, `recyclarr:9.1.0`-CLI-Smoke.
  - `Live API Bootstrap & media-sync E2E` sowie `Visual Browser E2E` (`playwright==1.66.1`, synthetische 14-Tage-CI-Artefakte in `EN`/`DE`, `1280×800` & `390×844`).
- **Zusätzliche nutzergemeldete Live-ARM64-Rootful-Abnahmen (synthetische Daten):**
  - **BP87r (`c873cef`):** 979 wiederhergestellte Dateien, 9/9 reale Dienst-DBs (`quick_check`), Pfade/Hashes/Modi, 5 negative Fail-closed-Fälle, Legacy-Restore ohne `requirements-banners.txt`, frischer `media-sync`-Build, Jellyfin-Login/Favorit/Resume/HTTP 206 bestanden.
  - **BP88:** frisches Pillow/`ffprobe`-`media-sync`-Image, synthetische `*arr`/SAB-Importe (identischer Hash), `first_import_scan` in `4 s` verifiziert (`0600`-State, 0 Extra-Scans nach Neustart), `MEDIA_SYNC_DRY_RUN=false` ohne `--apply` blieb Dry-run, `10 MiB`-Playability-Grenze (`media_server_checks.py`) bestätigt, lokaler Discord-Transport `POST`/`429`/Clamp/Recovery/`PATCH` ohne PNG-Reupload + Noto-Umlaute grün (**kein neuer echter Discord-API-Test**), Recyclarr `384m` DE-1080p (`28` Quality Sizes pending → 2. Sync `0/0/0`) & DE-4K (`0/0/0`), `integrity-hooks` und `code-server` bestanden.

### Bekannte ehrliche Grenzen

- **Öffentliche Beta (Vorabversion):** Kein stabiles Produktions-Release und nicht als `latest` markiert.
- **Offene moderate Dependabot-Meldung (`#1`):** `pillow` im optionalen `requirements-banners.txt` — [`GHSA-rr9w-vmjp-9cg9`](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9) (*medium*: `ImageMath`-Integer-Division/Modulo-Ausnahme). Nicht unterdrückt/geschlossen; `sync_banners.py` nutzt `ImageMath` nicht, und `pillow` wird nur mit `MEDIA_SYNC_INSTALL_BANNERS=true` installiert.
- **Externe Credentials / Konten (nicht CI-verifiziert):** Echte Discord-Webhook-API (BP88 prüfte nur lokalen Transport-Mock), `beszel-agent`-Hub-Pairing, `remote-cloudflare`, `remote-tailscale`, externes Caddy-ACME/Let's-Encrypt-TLS, echte Usenet-Provider/Indexer und urheberrechtlich geschützte/echte Downloads.
- **Hardware-/Plattform-/Rootless-Grenzen:** Hardware-GPU-Overlays, `cpu_thermal_limit.py` an physischen Sensoren, reales `host_maintenance.py --apply`, macOS/Windows/Podman sowie voller **Rootless-Docker-Support (`PUID > 0`)** (**Standard-Rootful-Docker bleibt empfohlen**; siehe [FIRST_RUN.md](FIRST_RUN.md#9-rootless-docker-notes--upstream-log-hygiene)).
- **Contract-/Hybrid-only & bewusste Sicherheitsgrenzen:** Destruktive Live-`*arr`-`auto_retention`-Löschungen, Live-Mutationen für Seerr/Maintainerr, `sab_queue_control`-Purges und vollständige Live-Sonarr-Quarantäne sind weiterhin Contract-/Hybrid-getestet. Automatisches Löschen unklarer SABnzbd-Queue-Slots ohne Herkunftsnachweis bleibt bewusst deaktiviert. Der Scan-Guard pausiert weder `LibraryMonitor` (`inotify`), manuelle UI-Scans noch interne `*arr`-Rescans. Kontrollierte Updates sind CLI-only. `*arr`-Container-Logs vertraulich behandeln (Sonarr `4.0.20` kann `apikey` bei HTTP-Fehlern loggen).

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
