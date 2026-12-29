# Öffentliche Entwicklungs-Roadmap

[English](ROADMAP.md) | Deutsch | [← Zurück zur README](README.de.md)

Diese Roadmap priorisiert die nächsten Entwicklungsschritte hin zu einem zuverlässigen, sicheren **Plug-and-play-Setup für eigene oder rechtmäßig erworbene/autorisierte Medien (`lawfully obtained/authorized media`)** — wobei persönliche Provider, Indexer und Benutzerkonten bewusst individuell und lokal gepflegt bleiben.

> [!NOTE]
> **Status:** **Alle 7 priorisierten Roadmap-Etappen (`#1`, `#7`, `#2`, `#3`, `#4`, `#5`, `#6`, `#8`)**, der **Jellyfin-12-`BoxSet`-Timing-Fix** (PR #24), der **eigenständige `install.py --apply --yes`-Clean-Host-E2E** (`tests/installer_clean_host_e2e.sh` in `e2e-clean-host.yml`, nativ `amd64`/`arm64`) sowie die **Härtungs-, Preset- und Paritätswelle nach `v0.4.0-beta.2`** (`oom_score_adj`-Experten-Defaults, `pending_alerts`-Integritäts-Retry, lockfreies Dry-run + Heartbeat-`fsync`, Backup-Geräteguards, opt-in Presets für Radarr/Sonarr/Prowlarr/SABnzbd/Bazarr/Jellyfin, Schema `1.1.0`, volle Web-Panel-Spiegelung aller 14 Bootstrap-Opt-ins und statischer Paritätstest `tests/test_wp4_parity.py`) sind **umgesetzt** (ehrliche Einzelabgrenzungen unten). Bestehende Defaults und Sicherheitsgrenzen auf `main` bleiben unverändert.

## Unverhandelbare Prinzipien & Sicherheitsgrenzen

- **Keine vordefinierten Quellen oder Indexer:** Keine gebündelten Usenet-Provider, Torrent-Tracker, Indexer-Listen oder urheberrechtlich geschützten Downloads.
- **Keine Secrets in Code, UI-Antworten, Logs oder State:** API-Keys, Passwörter und Tokens bleiben lokal in `0600`-`.env` bzw. Upstream-Konfigurationsdateien und werden nie im Browser oder in Git ausgegeben.
- **Kein roher Docker-Socket im Web-Control-Panel:** Der Standardmodus bleibt strikt read-only / plan-only / Bootstrap-Preview-only; lokales Apply, separater Stack-Start und Bootstrap-API-Apply erfordern das explizite CLI-Flag (`--enable-apply`), Loopback-Bindung, CSRF-/Host-/Origin-Prüfungen, Einmal-Nonces, gemeinsames Lock und hash-gebundene Bestätigung (weiterhin kein roher Docker-Socket und keine Stop-/Down-/Prune-/Update-Routen).
- **Keine ungeprüften Updates oder `:latest`-Tags:** Alle Dienste bleiben per Versions-Tag oder Digest gepinnt; Auto-Updates bleiben standardmäßig aus.
- **Fail-closed-Defaults & Eigenentwicklung:** Nur Loopback (`127.0.0.1`), Mount-Canary-Guards, Dry-run-Vorschauen, keine Fremdcode-Übernahme und möglichst reine Python-Standardbibliothek.

## Priorisierte Etappen

| Etappe | Punkte | Status | Ziel |
| :--- | :--- | :--- | :--- |
| **1. Diagnose & sicheres Recovery** | **#1** Read-only-`doctor`-Modus + **#7** `install_in_progress`-Marker & `--resume` | **Umgesetzt** | Sofortige einsteigerfreundliche Diagnose und sicheres Wiederaufnehmen nach Abbruch |
| **2. First-Run-Auto-Verdrahtung** | **#2** Optionales idempotentes `scripts/bootstrap_stack.py` v2 | **Umgesetzt** *(opt-in `--bazarr-link`; Seerr/Maintainerr geführt)* | Reibungslose lokale Verknüpfung (Root-Folder, Tags, Clients, Prowlarr→`*arr`) mit **0 Indexern** |
| **3. Autorisiertes Web-Apply/Start** | **#3** Explizites Opt-in `--enable-apply` in `scripts/web_panel.py` | **Umgesetzt** *(Opt-in `--enable-apply`)* | Kontrolliertes `.env`-Schreiben und readiness-geprüfter Stack-Start direkt aus dem lokalen Panel |
| **4. Web-Bootstrap-Integration** | **#4** Vorschau & explizites Apply-Gate für `bootstrap_stack.py` im Panel | **Umgesetzt** *(Opt-in `--enable-apply`)* | Vollständiger First-Run-Ablauf in der Loopback-UI ohne Offenlegung von Secret-Werten |
| **5. Kontrollierte Stack-Updates** | **#5** `scripts/update_stack.py` (Dry-run-Standard, Image-Diff, Health-Prüfung, Rollback-Hinweis) | **Umgesetzt** *(CLI-only)* | Reproduzierbare, geprüfte Updates ohne `:latest`-Tags oder blindes Image-Pruning |
| **6. Mount-Ausfall-Schutz** | **#6** Opt-in-Blockade für Bibliotheks-Scans in `media-sync` | **Umgesetzt** *(Opt-in)* | Schutz der Bibliotheks-Metadaten bei fehlenden oder wackeligen Speicher-Mounts |
| **7. Visuelle E2E & ARM64-Matrix** | **#8** Reproduzierbare synthetische Screenshots / Browser-E2E + ARM64-CI-Matrix | **Umgesetzt** *(CI-Artefakte; keine GPU-Runner)* | Verifizierte UI-Regressionen, ehrliche anonymisierte Vorschauen und native `amd64`/`arm64`-Abdeckung |

## Detaillierte Roadmap-Punkte

### #1 — Read-only-`doctor`-Diagnosemodus *(Etappe 1, gemeinsam mit #7)*
- **Status:** **Umgesetzt** (`scripts/toolkit/installer_doctor.py`, `python3 scripts/install.py --doctor [--lang en|de] [--json]`; Exitcodes: `0` healthy, `1` unhealthy/inconsistent, `2` incomplete, `3` unknown/not_installed)
- **Ehrliche Grenze:** Per synthetischer Fixtures, Fake-Compose-Runner, lokalem Loopback-HTTP-Testserver, Live-ARM64-Rootful-Prüfung (BP87r/BP88) sowie dem nativen `amd64`/`arm64`-Clean-Host-CI-Job `e2e-installer` (`tests/installer_clean_host_e2e.sh`) verifiziert.
- **Nutzen:** Gibt Einsteigern einen einzigen Read-only-Befehl für Host-Voraussetzungen, unvollständige Installationszustände, Container-Health (`docker compose ps --format json`), HTTP-Erreichbarkeit und Mount-Canaries — samt konkreten Copy-Paste-Fix-Befehlen ohne Fehlalarme durch eigene laufende Ports.
- **Aufwand:** Klein
- **Abhängigkeiten:** Keine (gemeinsam mit #7, damit abgebrochene Zustände sofort erkannt werden).
- **Wiederverwendbare Bausteine:** `scripts/healthcheck.py`, `scripts/toolkit/installer_core.py` (`check_start_readiness()`), `scripts/toolkit/installer_i18n.py`.
- **Acceptance-Tests:**
  - Synthetischer abgebrochener Zustand erzeugt klare Warnung/Fehler mit Exit≠0 und exaktem `--resume`-Befehl.
  - Fehlender oder `unhealthy`-Container liefert Exit≠0 samt konkretem Diagnosehinweis.
  - Regulär belegte Post-Install-Ports lösen keine falschen Konfliktfehler aus.
  - Ausgabe funktioniert sauber auf EN und DE (`--lang en|de`) ohne Secret- oder Pfad-Leaks.

### #7 — Sicherer `install_in_progress`-Recovery-Marker & `--resume` *(Etappe 1, gemeinsam mit #1)*
- **Status:** **Umgesetzt** (paralleles `0600`-Journal `<state>.recovery.json` + exklusives `fcntl.flock` `<state>.lock` in `scripts/toolkit/installer_core.py`; volle Rückwärtskompatibilität zu bestehenden `installer-state.json`-Dateien)
- **Nutzen:** Speichert einen atomaren `0600`-Statusübergang rund um mehrstufige Apply-Läufe, damit abgebrochene Vorgänge keinen unbemerkt halb fertigen Stack hinterlassen.
- **Aufwand:** Klein
- **Abhängigkeiten:** Gekoppelt mit #1 (`doctor` meldet den Marker).
- **Wiederverwendbare Bausteine:** `scripts/toolkit/installer_core.py` (State-JSON `0600`), `tests/test_installer.py`.
- **Acceptance-Tests:**
  - Simulierter Abbruch mitten im Apply hinterlässt `install_in_progress: true` in der `0600`-Statusdatei (ohne Secrets).
  - `install.py --resume` und `doctor` erkennen den unvollständigen Marker zuverlässig.
  - Nach erfolgreichem Resume wird `install_in_progress` idempotent entfernt, ohne bestehende lokale Secrets zu überschreiben.

### #2 — Optionales idempotentes `scripts/bootstrap_stack.py` v2 *(Etappe 2)*
- **Status:** **Umgesetzt** (`--discover-keys` mit `O_NOFOLLOW`-Pfadprüfung, Besitz-/Rechte-/Größenlimit, XML ohne DTD/Entities, `allow_redirects=False`, SSRF-Host-Allowlist, Recovery-Journal-Gate, nicht-interaktives `--apply --yes`, Prowlarr→Radarr/Sonarr mit **0 Indexern**).
- **Ehrliche Abgrenzung:** Seerr erfordert zuerst eine persönliche Erstanmeldung über Jellyfin, und Maintainerr bleibt bewusst frei von automatisch angelegten Löschregeln — beide bleiben geführte Checklisten in [SERVICE_SETUP.de.md](SERVICE_SETUP.de.md). Die grundlegende Bazarr-Kopplung zu Radarr/Sonarr ist strikt opt-in (`--bazarr-link` / Web-Panel `bazarr_link`, 0 Provider, `0600`-Backup, Readback-geprüft); Sprachen/Provider bleiben manuell.
- **Nutzen:** Schließt die Lücke zwischen „Container laufen“ und „Stack ist verknüpft und nutzbar“ durch optionale Dry-run-first-Verdrahtung: symlink-sichere lokale `config.xml`-Key-Erkennung (ohne Echo), Prowlarr→`*arr`-Registrierung und Seerr→Jellyfin/`*arr`-Verknüpfung — strikt mit **0 vordefinierten Indexern oder Usenet-Servern**.
- **Aufwand:** Mittel
- **Abhängigkeiten:** #1 (Readiness-Prüfung vor API-Aufrufen).
- **Wiederverwendbare Bausteine:** `scripts/bootstrap_stack.py`, `scripts/toolkit/http_client.py` (`sanitize_text`), `scripts/toolkit/installer_core.py`.
- **Acceptance-Tests:**
  - Symlink-`config.xml`-Pfade werden abgewiesen; reguläre Dateien werden ohne jede API-Key-Ausgabe gelesen.
  - Ein zweiter Lauf gegen einen bereits verknüpften Stack führt **0 ändernde POST/PUT-Aufrufe** aus (Idempotenz).
  - Es werden nachweislich **0 Indexer** und **0 Usenet-Server** angelegt.
  - Einzelne `401`- oder Timeout-Fehler bleiben pro Dienst isoliert und brechen gesunde Dienste nicht ab.

### #3 — Explizit lokal autorisiertes Apply & Start im Web-Panel *(Etappe 3)*
- **Status:** **Umgesetzt** (nur per CLI-Flag `--enable-apply` und `--authorized-data-root`, standardmäßig `404` / read-only; zweistufiges kurzlebiges Einmal-Nonce gebunden an Session, Aktion, `plan_sha256` und Konfigurations-Hash; serverseitig fixierte Roots mit Traversal-/Symlink-Prüfung; `run_host_setup=False`; separater readiness-geprüfter Start; isolierter CI-Job `web-panel-apply-e2e`)
- **Ehrliche Abgrenzung:** Keine `stop`/`down`/`prune`/`remove-orphans`/`update`/`bootstrap-apply`/Host-Setup-/rohen Docker-Socket-Routen. Die Apply-/Start-UI-Elemente sind über HTTP-/Statik-Tests, isolierten Compose-E2E und den Playwright-Browser-E2E-Workflow (`tests/visual_browser_e2e.py`, `amd64` + `arm64`, nur synthetische Daten) verifiziert.
- **Nutzen:** Ermöglicht die lokale Einrichtung direkt im Browser, während `scripts/web_panel.py` ohne explizites Opt-in-Flag (`--enable-apply`) weiterhin strikt read-only / plan-only bleibt.
- **Aufwand:** Mittel
- **Abhängigkeiten:** #1 und #7 empfohlen; separates Bestätigungs-Nonce / `plan_sha256`-Bindung.
- **Wiederverwendbare Bausteine:** `scripts/web_panel.py` (Auth-, CSRF-, Host/Origin-, CSP-Guards), `scripts/toolkit/installer_core.py` (`apply_plan()`, `check_start_readiness()`, `start_stack()`).
- **Acceptance-Tests:**
  - Ohne `--enable-apply` liefern `/api/apply` und `/api/start` weiterhin `404`.
  - Mit `--enable-apply` werden fehlendes CSRF, falsche `Origin`, fehlendes `CONFIRM` oder veralteter `plan_sha256` abgewiesen (`403`/`409`).
  - Eine gültige autorisierte Anfrage legt ein `0600`-Backup (bei vorhandener `.env`) an, bewahrt bestehende Secrets und startet ausschließlich die gewählten Profile/Overlays.
  - Keine Secret-Werte oder privaten absoluten Host-Pfade in HTTP-Antworten oder Logs.

### #4 — Web-Panel-Vorschau & Apply-Gate für `bootstrap_stack.py` *(Etappe 4)*
- **Status:** **Umgesetzt** (`POST /api/bootstrap/preview` read-only Standard + `POST /api/bootstrap/apply` hinter `--enable-apply`; gemeinsame `bootstrap_stack.py`-v2-Engine mit Proxy-freiem Loopback-HTTP, serverseitig fixierten Ports & internen URLs, opt-in In-Memory-`discover_keys` unter `authorized_data_root`, `.env` unverändert, gemeinsames Lock + Drift-Re-Check + Einmal-`"bootstrap"`-Nonce, **0 Indexer**, optionales `bazarr_link` mit 0 Providern, Seerr/Maintainerr manuell geführt, erweitertes Live-API-E2E gegen gepinnte Prowlarr-/Radarr-/Sonarr-Container)
- **Ehrliche Abgrenzung:** Vorschau- und Preset-Elemente im `#bootstrap-panel` sind über HTTP-/Statik-Tests, Live-API-E2E gegen gepinnte Container und den Playwright-Browser-E2E-Workflow (`tests/visual_browser_e2e.py`, `amd64` + `arm64`) verifiziert. Live-Bootstrap-Apply-Mutationen laufen im API-E2E-Harness (im Playwright-Job starten bewusst keine echten Upstream-Container).
- **Nutzen:** Rundet den lokalen First-Run-Ablauf im Browser ab: zeigt geplante Dienstverknüpfungen secret-frei an und erlaubt `bootstrap_stack.py --apply` nur nach expliziter Freigabe.
- **Aufwand:** Klein–Mittel
- **Abhängigkeiten:** #2 und #3.
- **Wiederverwendbare Bausteine:** `scripts/bootstrap_stack.py` (strukturiertes JSON aus `run_bootstrap()`), `scripts/web_panel.py` (`--enable-apply`-Gate).
- **Acceptance-Tests:**
  - Der Vorschau-Endpunkt liefert nur geplante Verknüpfungen ohne API-Keys oder Tokens.
  - Apply erfordert `--enable-apply`, gültiges CSRF, explizite Bestätigung und passenden `plan_sha256`.
  - Teilfehler (`401`/Timeout) werden pro Dienst sauber ausgewiesen, ohne übrige Dienste abzubrechen.

### #5 — Kontrollierte Stack-Updates (`scripts/update_stack.py`) *(Etappe 5)*
- **Status:** **Umgesetzt** *(CLI-only — keine Update-Route im Web-Panel)* (`scripts/update_stack.py`, `--dry-run`-Standard, explizite `--services` + unveränderliche `repo[:tag]@sha256:<64hex>`-Ziele oder `--diun-pending`, gemeinsamer exklusiver Lock + `install_in_progress`-/Symlink-/Update-Journal-Gates, fail-closed Prüfung aktiver Streams/Queues/Imports, verifiziertes Pflicht-Backup via `backup_configs.sh` + separate `0600`-`.env`-Sicherung, sequentielles `--no-deps --pull never`-Recreate mit Geschwister-ID-Prüfung, Health- & strikte HTTP-Probes, erhaltenes Altimage, DE/EN-Rollback-Anleitung inkl. DB-Migrations-Hinweis, realer isolierter Container-E2E via `tests/update_stack_e2e.sh`)
- **Nutzen:** Bietet einen Dry-run-Standard-Update-Workflow mit Vorabprüfungen (blockiert unvollständigen State und Symlinks), Image-Tag-/Digest-Diff, gezieltem `pull`/`up -d` nur für gewählte Profile, Health-Polling nach dem Update und exakten Rollback-Befehlen.
- **Aufwand:** Mittel
- **Abhängigkeiten:** #1 (`doctor`/Health-Checks) und #7 (`install_in_progress`-Guard).
- **Wiederverwendbare Bausteine:** `scripts/container_update_report.py`, `scripts/toolkit/installer_core.py` (`start_stack()`), `scripts/healthcheck.py`.
- **Acceptance-Tests:**
  - Verweigert Updates bei `install_in_progress: true` oder symlinkten Konfigurationsdateien.
  - Zeigt exakte Vorher-/Nachher-Versionstags/-Digests (kein `:latest`, kein blindes `image prune`).
  - Simulierter Health-Fehler nach dem Update liefert Exit≠0 samt exakten Rollback-Schritten auf die vorherigen gepinnten Images.

### #6 — Opt-in Mount-Ausfall-Schutz für Bibliotheks-Scans *(Etappe 6)*
- **Status:** **Umgesetzt** *(Opt-in `MEDIA_SYNC_ENABLE_SCAN_GUARD=false`; bestehende `StorageGuard`-Prüfungen bleiben aktiv)* (`scripts/toolkit/scan_guard.py`, `StorageGuard.snapshot_identity()`, atomarer `0600`-Status in `media_sync_state.json`, Baseline-`st_dev`/`st_ino`/Canary-Hash-Bindung mit manueller Hash-Bestätigung bei Abweichung, Stabilisierungs-Hysterese `MEDIA_SYNC_SCAN_GUARD_STABLE_CYCLES=3`, deduplizierte Opt-in-Ausfall-/Recovery-Alerts, Read-only-Doctor-Status sowie optionale live-verifizierte reversible Pause/Wiederherstellung von Jellyfins `RefreshLibrary`-Task-Triggern über `MEDIA_SYNC_SCAN_GUARD_PAUSE_JELLYFIN_TASK=false`).
- **Ehrliche Grenzen:** Kontrolliert nicht Jellyfins Echtzeit-`LibraryMonitor` (inotify), manuelle UI-Scans oder interne `*arr`-Rescan-Zeitpläne (Radarr/Sonarr bieten keine sichere per-Task-Trigger-Pause analog zu Jellyfin); blockiert aber alle von Blueprint ausgelösten Scans, Refreshes, Imports, Löschungen, Backlog-Suchen und Maintainerr-/Retention-Mutationen fail-closed, ohne Fallback-Canaries oder -Ordner anzulegen.
- **Nutzen:** Verhindert, dass `media-sync` Bibliotheks-Scans im Medienserver anstößt, wenn ein Speicher-Mount fehlt oder die Geräte-ID wechselt, und schützt so vor unnötigen Metadaten-Veränderungen bei kurzzeitigen Ausfällen.
- **Aufwand:** Klein
- **Abhängigkeiten:** Keine.
- **Wiederverwendbare Bausteine:** `scripts/toolkit/storage.py` (`StorageGuard`), `scripts/toolkit/media_server_checks.py`, `scripts/toolkit/sync_cards.py`.
- **Acceptance-Tests:**
  - Simuliertes fehlendes `.mount_ok` oder Geräte-ID-Wechsel unterdrückt Refresh-Trigger vollständig.
  - Erzeugt genau eine deduplizierte Warnkarte pro Ausfallfenster.
  - Scans starten erst wieder nach `N` aufeinanderfolgenden stabilen Speicherprüfungen.

### #8 — Reproduzierbare synthetische Screenshots / Browser-E2E & ARM64-CI-Matrix *(Etappe 7)*
- **Status:** **Umgesetzt** (`scripts/verify_ci_arch.sh` + native `ubuntu-24.04`-/ `ubuntu-24.04-arm`-Matrizen in `ci.yml`, `e2e-clean-host.yml`, `e2e-live-api.yml`, `e2e-optional-profiles.yml` + `tests/visual_browser_e2e.py` / `.github/workflows/e2e-visual-browser.yml` mit gepinntem `playwright==1.66.1`, `1280×800` & `390×844`, `EN`/`DE`, Read-only & `--enable-apply`, 14 Tage Screenshot-Artefakte)
- **Ehrliche Abgrenzung:** Keine QEMU-Emulation; alle 21 gepinnten Images besitzen verifizierte `linux/amd64`- und `linux/arm64`-Manifeste (`cloudflared` und `tailscale` nur per Manifest geprüft — token-gebundene Laufzeit). Hardware-GPU-Overlays, Thermalsensoren, voller Rootless-Docker-Support, externes Caddy-ACME-TLS und Live-Discord-Webhook-API-Zustellung (in BP88 nur per lokalem Transport-Mock getestet) liegen weiter außerhalb der CI.
- **Nutzen:** Ersetzt manuelle Screenshot-Aufnahmen durch einen isolierten Browser-Job gegen synthetische Fixtures (Token nie sichtbar) und prüft Tests sowie Compose-Konfiguration nativ auf `arm64`/`aarch64`.
- **Aufwand:** Klein–Mittel
- **Abhängigkeiten:** Keine (in separatem/optionalem Workflow, damit schnelle PR-CI schlank bleibt).
- **Wiederverwendbare Bausteine:** `README.md`, `README.de.md`, `scripts/run_tests.sh`, `.github/workflows/`.
- **Acceptance-Tests:**
  - Automatisierter Browser-E2E durchläuft Login, EN/DE-Wechsel, Wizard-Validierung, Plan-Vorschau und JSON-Export gegen synthetische Daten ohne CSP-/Konsolenfehler.
  - Erzeugte PNG-Vorschauen enthalten keine Tokens, Secrets oder echten Host-Pfade.
  - Die ARM64-CI-Matrix führt `./scripts/run_tests.sh` und `docker compose config --quiet` fehlerfrei aus.

## Qualitäts- & Zuverlässigkeitsaufgaben

| Aufgabe | Status | Umfang | Akzeptanzkriterien |
| :--- | :--- | :--- | :--- |
| **Bekannter Jellyfin-12-`BoxSet`-Timing-Test** | **Umgesetzt** | Wartet in `tests/live_e2e_harness.py` (PR #24) via `GET /ScheduledTasks` auf Idle von `Scan Media Library` / `Collection*` vor `BoxSet`-Create/Delete, inkl. nicht-sensitiver Fehlerdiagnose | Ursache dokumentiert und sauber behoben, ohne Lösch-/Erhalt-Assertions abzuschwächen |
| **Echter Installer-E2E-Workflow** | **Umgesetzt** | `e2e-installer`-Job in `.github/workflows/e2e-clean-host.yml` mit `tests/installer_clean_host_e2e.sh` nativ auf `ubuntu-24.04` (`amd64`) & `ubuntu-24.04-arm` (`arm64`) | Prüft `--plan` (0 Writes), Schutzgates (`--apply` ohne `--yes`, `--start-stack` ohne `--apply`, Standard-`--separate-device`), plain `--apply --yes` (`0600`-`.env`/State/Recovery, kein Auto-Start), explizites Jellyfin-only-`--start-stack` + Health/HTTP/`--doctor`, idempotentes Re-Run mit Erhalt synthetischer Secrets, Abbruch/`--resume`, modulares `media-management,usenet,automation` + `integrity-hooks` mit synthetischen Keys & sauberem Teardown |

## Bewusste Nicht-Ziele (außerhalb des Scopes)

- **Kein privilegierter All-in-One-Monolith:** Container bleiben isoliert nach dem Least-Privilege-Prinzip (kein `SYS_ADMIN`, kein `apparmor: unconfined`, keine unauthentifizierte `0.0.0.0`-Steuer-API).
- **Keine vordefinierten öffentlichen Tracker, Indexer oder Usenet-Provider:** Nutzer konfigurieren ausschließlich eigene rechtmäßig autorisierte Quellen lokal.
- **Keine `:latest`-Image-Tags oder blinde Auto-Updates:** Gepinnte, reproduzierbare Versionen/Digests bleiben Pflicht.
- **Kein roher Docker-Socket im Web-Control-Panel.**
- **Keine schwere Orchestrierungs-Umschreibung oder ungepflegte Dritt-Daemon-Abhängigkeit** (reine Python-Stdlib + Docker Compose bleiben die Wartbarkeitsbasis).
- **Keine Fremdcode-Übernahme:** Alle Roadmap-Umsetzungen entstehen eigenständig im Repository unter MIT-Lizenz.
