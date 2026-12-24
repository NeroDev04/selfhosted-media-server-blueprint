# Architektur & Kompatibilität

## Entwurfsprinzipien

1. **Minimaler Kern, optionale Erweiterungen:** Standardmäßig läuft ausschließlich `jellyfin` auf `127.0.0.1:8096`. Zusätzliche Dienste werden nur über explizite Compose-Profile (`--profile`) oder Overlays (`-f compose/<datei>.yml`) aktiviert.
2. **Hardwareunabhängigkeit:** Keine festen CPU-Kerne, GPU-Treiber, USB-Vendor-IDs, `fstab`-Pfade, Hostnamen oder RAM-/CPU-Budgets sind erzwungen.
3. **Fail-Closed-Betrieb:** Fehlende Mount-Canarys, geteilte Device-IDs (wenn Trennung verlangt ist), unsichere Backup-Archive, fehlende Secrets in opt-in Profilen oder leere APT-Quell-Allowlists brechen sicher ab.
4. **Lesender Standard:** Wartungs-, Audit-, Update- und Healthcheck-Skripte verändern standardmäßig weder Medien noch Container noch Host-Konfigurationen.

## Modulare Struktur

```text
docker-compose.yml              Kernservice (Jellyfin) + opt-in Profile
compose/                        Optionale GPU- und Thermal-Overlays
scripts/
  require_mount_entrypoint.sh   Fail-closed Mount- & Canary-Guard
  backup_configs.sh             Online-SQLite-Backup + optionaler Mirror/rclone
  restore_from_backup.sh        Tar-Slip-/Symlink-sicheres Restore + quick_check
  docker_maintenance.sh         Disk-Audit + opt-in Docker-Prune (Dry-Run-Standard)
  container_update_report.py    Read-only Registry-Report + deduplizierter Digest
  host_maintenance.py           Optionaler APT-/Reboot-Helfer (Dry-Run-Standard)
  cpu_thermal_limit.py          Optionaler Linux-cpufreq-Begrenzer (Dry-Run-Standard)
  diun_collect.sh               POSIX-sh JSONL-Sammler für Diun
  setup_host.sh                 Opt-in Verzeichnis-/Host-Vorbereitung (Dry-Run-Standard)
  healthcheck.py                Read-only Host-/Mount-/HTTP-Healthcheck
  media_audit.py                Read-only Medien-Organisations- & ffprobe-Prüfung
  run_tests.sh                  Isolierter Test- & Syntax-Runner
  toolkit/                      Reine Stdlib-Helfer (HTTP, State, Storage, Media, Notify)
host/                           Kommentierte, nicht auto-installierte OS-Vorlagen
templates/                      Optionale Container-Init-Beispiele
tests/                          Isolierte Tests mit ausschließlich synthetischen Fixtures
```

## Storage-Modell

Die Vorlage trennt konfigurierbar:
- `CONFIG_DIR`: persistente Container-Konfiguration und Datenbanken (empfohlen: lokale SSD)
- `DATA_ROOT`: Basis-/Canary-Pfad für Laufzeitprüfungen
- `MEDIA_DIR`: eigene/rechtmäßig vorhandene Medien (empfohlen: separates Laufwerk/NAS-Mount, im Container `:ro,rslave`)
- `TRANSCODE_DIR`: temporärer Transcoding-Cache (optional SSD/tmpfs nach RAM-Größe)
- `BACKUP_DIR` & optional `MIRROR_DIR`: lokale Backup-Ablage und optionaler Spiegel auf zweitem physischem Datenträger

`MEDIA_DIR` wird in Jellyfin standardmäßig **read-only** eingebunden (`:ro,rslave`), sodass der Medienserver keine Originaldateien verändern oder löschen kann.

## Geprüfte vs. ungeprüfte Plattformen

| Bereich | Status |
| :--- | :--- |
| Linux `x86_64` | Tests, Syntax-Checks & `docker compose config` ausgeführt |
| Python `3.12.3` (nur Stdlib) | Ausgeführt & getestet |
| GNU Bash `5.2.21` / `sh` | Ausgeführt & getestet |
| Docker Compose `v2.40.3` | Konfigurationsvalidierung ausgeführt |
| `arm64` / `aarch64` | **Nicht laufzeitgeprüft** — Image-Kompatibilität & Performance lokal testen |
| macOS / Windows / Podman | **Nicht geprüft** — GNU-`tar`-Optionen & Linux-`stat`/sysfs weichen ab |
| Hardware-Transcoding (`compose/gpu-*.yml`) | **Nur Syntax geprüft** — GPU-Passthrough auf Zielhost testen |
| `cpu_thermal_limit.py` / `host/modprobe/*` | Unit-getestet mit Fake-Sysfs; **nicht auf Zielhardware erprobt** |
| Gepinnte Container-Images | Referenzen lesend per Registry-API geprüft; **kein Live-Pull** |
