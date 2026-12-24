# Backup & Wiederherstellung (`BACKUP_RESTORE.md`)

## Backup (`scripts/backup_configs.sh`)

Das Backup-Skript erstellt konsistente Konfigurations- und SQLite-Snapshots ohne Live-Datenbanken im laufenden Betrieb inkonsistent zu kopieren:

1. Online-Snapshot aller gefundenen SQLite-Datenbanken (`.db`, `.sqlite`, `.sqlite3`) unter `CONFIG_DIR` via Python `sqlite3.Connection.backup()`.
2. Integritätsprüfung jedes Snapshots mit `PRAGMA quick_check` (Fail-Closed bei Fehler).
3. Archivierung von `docker-compose.yml`, `compose/`, `scripts/`, `host/`, `README.md`, `CONFIG_DIR` (ohne Caches/Logs/Live-DBs/Medien/Tailscale-State) sowie optional `DATA_DIR/*.json`.
4. Atomares `gzip -t` und Inhaltsprüfung des fertigen Archivs (`0600` in einem `0700`-Verzeichnis).
5. **Optionale Erweiterungen (standardmäßig deaktiviert):**
   - `BACKUP_INCLUDE_ENV=false`: `.env` wird standardmäßig **nicht** ins Archiv gepackt.
   - `MIRROR_DIR`: wenn gesetzt, wird das Archiv mit Fail-Closed-Mount-Guard (separate Device-ID + Canary) auf einen zweiten Datenträger gespiegelt.
   - `BACKUP_PRUNE_ENABLED=false`: keine automatische Löschung alter Backups ohne Opt-in.
   - `OFFSITE_RCLONE_REMOTE`: optionaler generischer `rclone`-Sync (z. B. zu einem verschlüsselten `crypt`-Remote); `OFFSITE_PRUNE_ENABLED=false` standardmäßig.

```bash
# 1. Vorschau ohne Änderungen
./scripts/backup_configs.sh --dry-run

# 2. Lokales Backup erstellen
./scripts/backup_configs.sh

# 3. Beispiel mit Spiegelung auf zweites gemountetes Laufwerk
MIRROR_DIR=/srv/media/backups MEDIA_DIR=/srv/media ./scripts/backup_configs.sh
```

> [!TIP]
> Für Off-Site-Backups empfiehlt sich ein verschlüsseltes `rclone crypt`-Remote, besonders wenn `BACKUP_INCLUDE_ENV=true` genutzt wird.

## Wiederherstellung (`scripts/restore_from_backup.sh`)

Vor jeder Änderung prüft das Skript:
- `gzip -t` Integrität
- **Archivsicherheit (Fail-Closed):** lehnt absolute Pfade, `..`-Traversal, Symlinks, Hardlinks, FIFOs und Gerätedateien strikt ab
- Vorhandensein von `docker-compose.yml` und optional `MIN_SQLITE_DBS`
- `PRAGMA quick_check` auf jedem entpackten SQLite-Snapshot

Im nicht-interaktiven Betrieb ohne `--yes` bricht das Skript sicher ab. Mount-Canaries werden nur mit explizitem `--create-canary` angelegt, `.env` nur mit `--restore-env` zurückgespielt.

```bash
# Vorschau & vollständige Validierung ohne Systemeingriff
./scripts/restore_from_backup.sh --dry-run /pfad/zu/mediaserver_configs_YYYYMMDD_HHMMSS.tar.gz

# Interaktives Zurückspielen (fragt vor Überschreiben nach)
./scripts/restore_from_backup.sh /pfad/zu/mediaserver_configs_YYYYMMDD_HHMMSS.tar.gz
```

Nach dem Restore:
1. Container stoppen (falls sie noch liefen), bevor wiederhergestellte SQLite-Dateien genutzt werden.
2. `.env` prüfen (`chmod 600 .env`) und Mount-Guards verifizieren.
3. `docker compose config >/dev/null && docker compose up -d`.
4. `python3 scripts/healthcheck.py ...` ausführen.
