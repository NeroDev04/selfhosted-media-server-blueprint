# Self-Hosted Media Server Blueprint

[English](README.md) | Deutsch

[![CI](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/ci.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/ci.yml)
[![Clean-Host E2E](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-clean-host.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-clean-host.yml)
[![Live API E2E](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-live-api.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-live-api.yml)
[![Optional Profiles E2E](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-optional-profiles.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-optional-profiles.yml)
[![Visual Browser E2E](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-visual-browser.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-visual-browser.yml)

**Aktuelle Vorabversion:** [`v0.4.0-beta.2`](CHANGELOG.de.md) (Public Beta — [Alle Releases](https://github.com/NeroDev04/selfhosted-media-server-blueprint/releases))

**Modularer, standardmäßig sicherer Docker-Compose-Blueprint für einen selbstgehosteten Medienserver — mit geführtem DE/EN-Installer, lokalem Web-Control-Panel und opt-in Automation.**

Starte mit einem minimalen Jellyfin-Kern auf `127.0.0.1:8096` und aktiviere nur die Profile, Overlays und sicherheitsgeprüften Funktionen, die du wirklich brauchst.

> [!IMPORTANT]
> **Ausschließlich für eigene oder rechtmäßig erworbene/autorisierte Medien (`lawfully obtained/authorized media`).** Dieses Repository enthält **keine Zugangsdaten, keine vorkonfigurierten Provider oder Indexer, keine echten Medientitel, keine urheberrechtlich geschützten Downloads und keine private Host-Topologie**. Alle optionalen Funktionen starten deaktiviert im Dry-run-Modus; alle Beispiele und Testdaten sind synthetisch.

## Warum dieser Blueprint?

- **Minimaler Kern, modularer Ausbau:** `docker compose up -d` startet nur Jellyfin (Medien read-only). 13 optionale Profile (20 Dienste) und 5 Overlays bleiben bis zum Opt-in aus.
- **Eine gemeinsame Konfigurations-Engine:** CLI-Installer (`scripts/install.py`), lokales Web-Control-Panel (`scripts/web_panel.py`) und JSON-Exporte nutzen dasselbe versionierte `installer_schema.json` (`1.1.0`, abwärtskompatibel zu `1.0.0`), `installer_core.py`, die zentralen DE/EN-Kataloge und den statischen Paritätstest (`tests/test_wp4_parity.py`).
- **Fail-closed-Sicherheit ab Werk:** Nur Loopback-Ports (`127.0.0.1`), leere `.env.example`-Secrets, Mount-Canary-Guards, Dry-run-Vorschauen und explizite Bestätigungen vor jeder ändernden Aktion.
- **Keine Python-Drittpakete:** Alle Skripte, der Daemon, der Installer und das Web-Panel laufen rein auf Python `3.10+`-Standardbibliothek und POSIX-/GNU-Shell-Tools.
- **Ehrliche Verifikation:** Die automatisierte CI prüft **404/404** isolierte Unit-/Integrationstests auf **nativen `linux/amd64`- und `linux/arm64`-Runnern (0 Skips in CI)**, Compose-Validierung, ShellCheck, Container-Builds, einen realen isolierten Container-Update-E2E und Live-Local-API-E2E-Checks. Vollständige Matrix & Grenzen: [FEATURES.de.md](FEATURES.de.md).

## Schneller Einstieg

### Weg A — Geführter CLI-Installer (Dry-run-Standard)

```bash
# Interaktive Einrichtung (Englisch Standard; --lang de für Deutsch)
python3 scripts/install.py --lang de
python3 scripts/install.py

# Nicht-interaktive Vorschau, Read-only-Diagnose & versioniertes Schema prüfen
python3 scripts/install.py --lang de --list-options
python3 scripts/install.py --plan --json
python3 scripts/install.py --lang de --doctor
```

Erst nach Prüfung wird geschrieben (`--apply` legt `.env` & Statusdatei mit `0600` an und bewahrt bestehende lokale Secrets). Der Container-Start bleibt ein separates Opt-in (Standard NEIN: `--start-stack`).

### Weg B — Lokales Web-Control-Panel (Planung Standard; Opt-in `--enable-apply`)

```bash
# Standard: strikt read-only / nur Planung unter http://127.0.0.1:8787 (Einmal-Token auf stderr)
python3 scripts/web_panel.py

# Optional: lokales Apply & separaten readiness-geprüften Start explizit freigeben (nur Loopback)
python3 scripts/web_panel.py --enable-apply
```

Echte Host-/Docker-Voraussetzungen prüfen, Profile/Overlays/Optionen auf DE oder EN wählen, den live validierten Compose-Befehl ansehen und eine secret-freie `installer-config.json` exportieren — lokal weiterverwendbar mit:

```bash
python3 scripts/install.py --config-file installer-config.json --plan
python3 scripts/install.py --config-file installer-config.json --apply
```

### Weg C — Manueller Minimalkern

```bash
./scripts/run_tests.sh
./scripts/setup_host.sh --dry-run
docker compose config >/dev/null
docker compose up -d
```

Mount-Canary-Einrichtung steht in [QUICKSTART.md](QUICKSTART.md); Dienstverdrahtung (`bootstrap_stack.py`), **Jellyfin-Echtzeitüberwachung** (`EnableRealtimeMonitor=true` für lokale Laufwerke sowie einmaliger `MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN=true` nach dem ersten realen Import in eine leere Bibliothek; manueller Scan/12h-Fallback bei `media-sync` aus oder NFS/SMB; Read-only-Status in `install.py --doctor` & Bootstrap-Vorschau), Speicherlayout, Reverse-Proxy und Upgrade/Rollback in [FIRST_RUN.md](FIRST_RUN.md).

## Voraussetzungen & Sicherheitsgrenzen

| Bereich | Voraussetzung / Garantie |
| :--- | :--- |
| **Host** | Linux **`amd64` (`ubuntu-24.04`) & `arm64` (`ubuntu-24.04-arm`) nativ in CI verifiziert** (0 Skips; macOS / Windows / Podman nicht CI-verifiziert); Python `3.10+`, GNU Bash, Docker Engine + Compose v2; **Standard-Rootful-Docker empfohlen** (Rootless `PUID > 0` hat reproduzierbare Subuid-/`EACCES`-Grenzen — siehe [FIRST_RUN.md](FIRST_RUN.md#9-rootless-docker-notes--upstream-log-hygiene)); feste Container-/Netznamen verhindern parallele Stacks auf demselben Daemon (fail-closed Kollisionscheck) |
| **Web-Panel** | **Standardmäßig read-only / nur Planung & Bootstrap-Vorschau** (`404` auf ändernden Routen). Optionales CLI-Flag `--enable-apply` schaltet nonce- & `plan_sha256`-gebundenes lokales Apply (`0600`), separaten Stack-Start sowie opt-in `bootstrap_stack.py`-v2-API-Verdrahtung frei (Key-Discovery nur im RAM, `.env` unverändert, 0 Indexer, optionales `bazarr_link` / `--bazarr-link` mit 0 Providern, Seerr/Maintainerr manuell geführt) — weiterhin keine Stop-, Down-, Prune-, Update-, Shell- oder Docker-Socket-Endpunkte; strikt Loopback `127.0.0.1` / `::1`; kein CORS; Token + `HttpOnly; SameSite=Strict` + CSRF + strikte `Host`/`Origin`/CSP (ohne CDNs) |
| **Geheimnisse** | Werden manuell in die lokale `.env` eingetragen (nie abgefragt, gespeichert oder geloggt); `.env` standardmäßig von Backups ausgeschlossen |
| **Speicherschutz** | Medien `:ro,rslave` in Jellyfin/Maintainerr/`media-sync`; startet fail-closed nicht ohne `.mount_ok`-Canary (bzw. auf dem Root-Dateisystem) |
| **Destruktive Aktionen** | Retention, Pruning, Deletion-Sync und Auto-Updates standardmäßig **AUS / Dry-run**; Details zu den drei Speichermodi in [FEATURES.de.md](FEATURES.de.md#drei-unterschiedliche-speichermodi-alle-standardmäßig-aus--dry-run) |
| **Externe Quellen** | Keine vorkonfigurierten Usenet-Provider, Indexer, Qualitäts-YAMLs oder Dritt-Themes — eigene autorisierte Konfiguration nötig |

## Architektur-Überblick

```mermaid
flowchart LR
  subgraph Setup["Gemeinsame Setup-Schicht (ohne Secrets)"]
    CLI["scripts/install.py\n(DE / EN CLI)"]
    WEB["scripts/web_panel.py\n(127.0.0.1 Planung / --enable-apply)"]
    CORE["installer_schema.json\ninstaller_core.py + i18n"]
    CLI --> CORE
    WEB --> CORE
  end

  CORE -->|"Dry-run-Plan / 0600 .env"| GUARD["Speicher- & Mount-Guard\n(.mount_ok + Gerätecheck)"]

  subgraph Stack["Docker-Compose-Stack (Loopback 127.0.0.1)"]
    CORE_SVC["Kern: Jellyfin :8096\n(Medien :ro,rslave)"]
    ARR["Opt-in: media-management\nRadarr · Sonarr · Bazarr"]
    USENET["Opt-in: usenet\nSABnzbd · Prowlarr"]
    EXTRA["Opt-in: requests · retention\nquality-profiles · proxy"]
    OPS["Opt-in: automation (Dry-run)\nmonitoring · updates · autoheal"]
  end

  GUARD --> CORE_SVC
  GUARD --> ARR
  ARR <--> USENET
  EXTRA -.-> CORE_SVC
  OPS -.-> CORE_SVC
  OPS -.-> ARR
```

Vollständiger Modulaufbau und Paritätsinventar: [ARCHITECTURE.md](ARCHITECTURE.md).

## Vorschauen & Screenshots

> [!NOTE]
> **Screenshot-Status (ehrlicher Hinweis):** Web-Control-Panel-PNG-Screenshots (`EN`/`DE`, `1280×800` & `390×844`, Read-only & `--enable-apply`) entstehen deterministisch auf **nativen `amd64`- und `arm64`-Runnern** als 14-Tage-CI-Artefakte über **[Visual Browser E2E](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-visual-browser.yml)** (`tests/visual_browser_e2e.py`, gepinntes `playwright==1.66.1`, keine externen Requests, keine Secrets). Unten steht eine synthetische **Composite-Cinema-Banner**-Vorschau aus dem **echten** Python-Renderer (`scripts/toolkit/sync_banners.py` via `tests/render_banner_previews.py`, rein prozedurale Platzhalter-Poster/Backdrops, `attachment://hero.png`, `allowed_mentions: {"parse": []}`). Das optionale gepinnte `pillow==13.0.0` (`MEDIA_SYNC_INSTALL_BANNERS=true` / `requirements-banners.txt`) wird ausschließlich für `modern`-PNG-Banner benötigt; `classic` und Textmodus bleiben rein Stdlib-only. Der 24-PNG-Text-Embed-Vergleich liegt weiter im CI-Artefakt `discord-card-previews`.

![Synthetische Discord-Vorschau moderner Composite-Cinema-Banner (DE)](docs/previews/discord-cards-de.png)

So lassen sich echte, secret-freie Vorschauen lokal mit synthetischen Fixture-Daten prüfen oder aufnehmen:

```bash
# 1. Lokales Web-Control-Panel (http://127.0.0.1:8787 öffnen und Terminal-Token einfügen)
python3 scripts/web_panel.py

# 2. Geführter Installer als Dry-run-Vorschau (DE oder EN)
python3 scripts/install.py --plan --lang de --profiles media-management,usenet --overlays integrity-hooks

# 3. Synthetische Benachrichtigungs-/Fortschrittskarten (keine Netzwerk-/Dateisystemänderungen)
python3 scripts/media_sync.py --mock-demo

# 4. Deterministischer Playwright-Browser-E2E & Screenshots (optionale Dev-Abhängigkeit; Runtime bleibt Stdlib-only)
python3 -m pip install -r tests/requirements-visual-e2e.txt
python3 -m playwright install chromium
python3 tests/visual_browser_e2e.py --out-dir ./visual-e2e-artifacts --arch local
```

<details>
<summary>Verifizierte Beispielausgabe von <code>python3 scripts/media_sync.py --mock-demo</code> (synthetisches Fixture)</summary>

```json
{
  "mode": "mock-demo",
  "cards": [
    {
      "kind": "progress",
      "severity": "info",
      "title": "Example Documentary (2025)",
      "stage": "Downloading",
      "progress_pct": 64.0,
      "progress_bar": "########----",
      "quality": "1080p / HEVC",
      "lines": [
        "Stage: Downloading",
        "Progress: [########----] 64%",
        "Size: 4.10 GiB",
        "Format: 1080p / HEVC",
        "Synthetic demo item (no real download active)."
      ]
    },
    {
      "kind": "event",
      "event_type": "retention_proposal",
      "severity": "info",
      "title": "Storage threshold dry-run notice",
      "lines": [
        "Stage: 1 (dry-run proposal only)",
        "Protected tags respected: keep, favorite, protected",
        "Deletions executed: 0"
      ]
    }
  ]
}
```

</details>

## Roadmap

1. **Diagnose & sicheres Recovery (#1 + #7 — Umgesetzt):** Read-only-`--doctor`-Modus (`0` healthy, `1` unhealthy/inconsistent, `2` incomplete, `3` unknown/not_installed) kombiniert mit atomarem `0600`-`install_in_progress`-Recovery-Journal, exklusivem Apply-Lock und explizitem `--resume`.
2. **Plug-and-play-Verdrahtung, autorisiertes Panel, Updates & Scan-Guard (`#2`, `#3`, `#4`, `#5`, `#6` — Umgesetzt):** Optionales idempotentes `scripts/bootstrap_stack.py` v2 (0 Indexer; optionales `--bazarr-link` mit 0 Providern; Seerr/Maintainerr manuell geführt), opt-in `--enable-apply` im Web-Panel, Browser-Bootstrap-Vorschau/Apply, CLI-only `scripts/update_stack.py` (unveränderliche `@sha256`, Pflicht-Backup, `--no-deps`, DE/EN-Rollback) sowie der opt-in Storage-Ausfall-Scan-Guard (`scan_guard.py`, Identitätsbindung, Hysterese, reversible Jellyfin-`RefreshLibrary`-Trigger-Pause) sind umgesetzt.
3. **Visuelle QS & Multi-Arch (#8 — Umgesetzt):** Native `ubuntu-24.04`- (`amd64`) & `ubuntu-24.04-arm`- (`arm64`) CI-/E2E-Matrizen mit `scripts/verify_ci_arch.sh` sowie Playwright-Browser-E2E & synthetische Screenshot-Artefakte (`tests/visual_browser_e2e.py`). *(Jellyfin-12-`BoxSet`-Timing-Test in PR #24 behoben.)*

Vollständige Prioritäten, Abhängigkeiten, wiederverwendbare Bausteine, Nicht-Ziele und Acceptance-Tests: **[ROADMAP.de.md](ROADMAP.de.md)** ([English](ROADMAP.md)). *(Der eigenständige `install.py --apply --yes`-Clean-Host-E2E läuft nativ auf `amd64`/`arm64` in `e2e-clean-host.yml`.)*

## Über dieses Projekt

Dieser Blueprint entstand aus einem über Monate gewachsenen persönlichen Medienserver-Setup und wurde mit KI-Unterstützung generalisiert, weiterentwickelt, dokumentiert und getestet, damit auch Einsteiger ihn nutzen können. Er enthält bewusst keine privaten Details, keine echten Medien oder Zugangsdaten und macht keine übertriebenen Sicherheitsversprechen — starte in einer isolierten Testumgebung mit aktivem Dry-run.

## Dokumentation

| Datei | Inhalt |
| :--- | :--- |
| [CHANGELOG.de.md](CHANGELOG.de.md) | Release Notes für `v0.4.0-beta.2`, Upgrade-Hinweise, getestete Pfade & ehrliche Grenzen ([EN](CHANGELOG.md)) |
| [FEATURES.de.md](FEATURES.de.md) | Vollständige Funktionsmatrix, 3 Speichermodi, Befehle, CI-Stand & ehrliche Grenzen ([EN](FEATURES.md)) |
| [ROADMAP.de.md](ROADMAP.de.md) | Priorisierte Entwicklungs-Roadmap, Abhängigkeiten, Nicht-Ziele & Acceptance-Tests ([EN](ROADMAP.md)) |
| [QUICKSTART.md](QUICKSTART.md) | Installer, Wizard, manuelles Setup, Mount-Guard, Aktivierung optionaler Profile |
| [FIRST_RUN.md](FIRST_RUN.md) | Dienstverdrahtung (`bootstrap_stack.py`), doppelte `media-sync`-Freigabe, frischer Rebuild nach Updates, Single-/Two-Tier-Speicher, LAN/Caddy-Proxy, Upgrade/Rollback |
| [SERVICE_SETUP.de.md](SERVICE_SETUP.de.md) | Geführte Checklisten für Bazarr, Seerr, Maintainerr, optionale Jellyfin-Plugins und hardwareabhängiges Tuning |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Repository-Layout, `media-sync`-Sicherheitsfluss, Paritätsmatrix |
| [SECURITY.md](SECURITY.md) | Bedrohungsmodell, Loopback-/Web-Panel-Garantien, Opt-in-Risiken (`docker.sock`, APIs) |
| [BACKUP_RESTORE.md](BACKUP_RESTORE.md) | Konsistentes SQLite-Backup/Restore, Tar-Slip-/Symlink-Guards, optionales verschlüsseltes `rclone` |
| [AI_SETUP.md](AI_SETUP.md) | Optionaler datenschutzsicherer KI-Planungsprompt ohne Secrets |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | Referenzierte (nicht gebündelte) Upstream-Projekte & offizielle Doku |
| [LICENSE](LICENSE) | MIT-Lizenz (`Copyright (c) 2026 NeroDev04`) |
