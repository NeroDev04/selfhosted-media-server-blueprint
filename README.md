# Self-Hosted Media Server Blueprint

Hardwareunabhängige, sicher voreingestellte Docker-Compose- und Betriebsvorlage zum Betreiben eines eigenen Medienservers **ausschließlich für eigene beziehungsweise rechtmäßig vorhandene Medien**.

> [!IMPORTANT]
> Dieses Repository ist ein **bereinigtes Blueprint ohne produktive Zugangsdaten, ohne reale Medientitel, ohne Indexer-/Beschaffungs-Konfigurationen und ohne private Host-Topologie**. Alle Beispiele und Test-Fixtures sind synthetisch.

## Wofür ist diese Vorlage gedacht?

- Selbstgehostetes Streaming eigener Videos, Aufnahmen, Serien oder Heimfilme über **Jellyfin**.
- Fail-closed Schutzmechanismen (Mount-Canary, separate Geräteprüfung, `--dry-run`-Standards, keine automatischen Löschungen oder Updates).
- Generische, wiederverwendbare Betriebs- und Wartungsskripte (SQLite-konsistentes Backup/Restore, Healthchecks, Read-only-Medienprüfung, Read-only-Update-Bericht, opt-in Host-Helfer).
- Optionale, strikt deaktivierte Compose-Profile für Monitoring, Update-Benachrichtigungen, Autoheal, Remote-Zugriff und Web-Editor.

## Sichere Standardwerte (Out-of-the-Box)

- **Nur Loopback:** Alle Web-Oberflächen (inkl. Jellyfin) binden standardmäßig ausschließlich an `127.0.0.1` (`BIND_ADDRESS=127.0.0.1`). Keine externen Ports ohne ausdrückliche Anpassung.
- **Keine Standardpasswörter:** Alle Secret-Variablen in [`.env.example`](.env.example) sind leer. Optionale Dienste mit Passwort-/Token-Bedarf (`code-server`, `cloudflared`, `beszel-agent`) verweigern den Start ohne lokale Konfiguration.
- **Keine automatischen Medienlöschungen:** Es ist keine Lösch-Automatik enthalten; `scripts/media_audit.py` arbeitet strikt lesend.
- **Keine automatischen Container-Updates, Host-Updates oder Reboots:** Wartungs-, Setup- und Docker-Skripte starten standardmäßig im **Dry-Run** und erfordern explizites lokales Opt-in (`--apply`, Policy-Flags).
- **Keine GPU-/Hardware-Zwänge:** Hardware-Transcoding, CPU/RAM-Limits, Pfade, UID/GID, Zeitzone und optionale Linux-Tuning-Vorlagen sind vollständig konfigurierbar.
- **Keine versteckte KI-Pflicht:** Die Einrichtung funktioniert vollständig manuell ([QUICKSTART.md](QUICKSTART.md)); optional steht ein datensparsamer KI-Prompt bereit ([AI_SETUP.md](AI_SETUP.md)).

## Architektur auf einen Blick

| Komponente | Standard | Zweck |
| :--- | :--- | :--- |
| `jellyfin` | aktiv (nur `127.0.0.1:8096`) | Medienserver für eigene/rechtmäßig vorhandene Medien |
| `compose/gpu-*.yml` | optional (Overlay) | Intel VA-API/QSV, generisches VA-API oder NVIDIA (ungetestete Vorlage) |
| `compose/thermal-linux-example.yml` | optional (Overlay) | Linux `cpufreq`/`hwmon` Temperaturbegrenzung (Dry-Run-Standard) |
| Profil `monitoring` | deaktiviert | `socket-proxy` (GET-only), `beszel`, `beszel-agent`, `dozzle` |
| Profil `updates` | deaktiviert | `socket-proxy` + `diun` (nur Benachrichtigungssammler, kein Auto-Update) |
| Profil `autoheal` | deaktiviert | Label-basiertes Opt-in-Restart (`autoheal=true`, mountet Docker-Socket RW!) |
| Profil `remote-cloudflare` | deaktiviert | Ausgehender Cloudflare Tunnel (erfordert Token) |
| Profil `remote-tailscale` | deaktiviert | Tailscale im Userspace-Modus (keine vorgegebenen Tailnet-Werte) |
| Profil `tools` | deaktiviert | `code-server` (nur Loopback, Pflichtpasswort) |

## Schnellstart (manuell)

```bash
cp .env.example .env && chmod 600 .env
./scripts/setup_host.sh --dry-run
# Danach .env lokal anpassen (Pfade, PUID/PGID, TIMEZONE, ggf. Limits)
./scripts/run_tests.sh
docker compose config >/dev/null
docker compose up -d
```

Vollständige Schritt-für-Schritt-Anleitung (inkl. externer Festplatte & Mount-Canary): [QUICKSTART.md](QUICKSTART.md).

## Dokumentation

| Datei | Inhalt |
| :--- | :--- |
| [QUICKSTART.md](QUICKSTART.md) | Manuelle Installation ohne KI, Mount-Guard, optionale Overlays & Profile |
| [AI_SETUP.md](AI_SETUP.md) | Optionaler Copy-Paste-Prompt für KI-gestützte Ersteinrichtung mit klaren Datenschutzregeln |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Modulare Compose-Architektur, Verzeichnislayo­ut, Kompatibilitätsstatus |
| [SECURITY.md](SECURITY.md) | Sicherheitsmodell, Loopback-Standard, Docker-Socket-Risiken, Secret-Hygiene |
| [BACKUP_RESTORE.md](BACKUP_RESTORE.md) | Konsistentes SQLite-Backup/Restore, Tar-Slip-Schutz, optionales verschlüsseltes Off-Site-Backup |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | Hinweise zu referenzierten (nicht gebündelten) Drittanbieter-Images |
| [LICENSE](LICENSE) | MIT-Lizenz (`Copyright (c) 2026 NeroDev04`) |

## Wichtige Betriebsbefehle

```bash
# Isolierte Tests, Syntaxchecks & Compose-Validierung
./scripts/run_tests.sh

# Read-only Healthcheck (Mount-Canary, RAM/Disk, optional Jellyfin)
python3 scripts/healthcheck.py --data-dir ./runtime/data --media-dir ./runtime/media --jellyfin-url http://127.0.0.1:8096

# Read-only Medienprüfung (löscht oder verschiebt niemals Dateien)
python3 scripts/media_audit.py /pfad/zu/eigenen-medien --type movie --probe

# Backup (zuerst Dry-Run!)
./scripts/backup_configs.sh --dry-run
./scripts/backup_configs.sh

# Restore-Vorschau (prüft Archivsicherheit + SQLite quick_check)
./scripts/restore_from_backup.sh --dry-run /pfad/zum/backup.tar.gz

# Docker-Wartung (Standard ist Dry-Run; Prune erfordert --apply + Opt-in-Flags)
./scripts/docker_maintenance.sh --dry-run

# Read-only Update-Bericht (verändert keine Container)
python3 scripts/container_update_report.py --dry-run
```

## Bekannte Einschränkungen & geprüfte Plattformen

- **Geprüfte Testumgebung:** Linux `x86_64`, Python `3.12.3`, GNU Bash `5.2.21`, Docker Compose `v2.40.3`.
- **Nicht verifiziert:** `arm64`/`aarch64`-Laufzeittests, macOS/Windows-Hosts, Podman, Hardware-Transcoding (`gpu-intel.yml`, `gpu-vaapi-generic.yml`, `gpu-nvidia.yml`), `cpu_thermal_limit.py` an echter Hardware, Live-Pulls der Container-Images sowie `host_maintenance.py --apply` mit echtem `apt`.
- `scripts/backup_configs.sh` nutzt GNU-`tar`-Optionen (`--transform`, `--warning=no-file-changed`).
- `templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example` verändert eine Binärdatei im `linuxserver/jellyfin`-Container und muss nach jedem Image-Update neu geprüft werden.
