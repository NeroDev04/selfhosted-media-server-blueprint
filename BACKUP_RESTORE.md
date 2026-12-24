# Backup & Restore (`BACKUP_RESTORE.md`)

## Backup (`scripts/backup_configs.sh`)

The backup script creates consistent configuration and SQLite snapshots across Jellyfin and any enabled optional profiles without copying live databases unsafely:

1. Online snapshot of all discovered SQLite databases (`.db`, `.sqlite`, `.sqlite3`) under `CONFIG_DIR` via Python `sqlite3.Connection.backup()`.
2. Integrity check of every snapshot using `PRAGMA quick_check` (fail-closed on error).
3. Archives `docker-compose.yml`, `compose/`, `scripts/`, `host/`, `README.md`, `CONFIG_DIR` (excluding caches/logs/live DBs/media/Tailscale state), and optional `DATA_DIR/*.json` (including `media_sync_state.json` when present).
4. Atomic `gzip -t` and archive content validation (`0600` file inside a `0700` directory).
5. **Optional extensions (all disabled by default):**
   - `BACKUP_INCLUDE_ENV=false`: `.env` is **not** included by default.
   - `MIRROR_DIR`: mirrors the archive to a second drive with a fail-closed mount guard (distinct device ID + canary).
   - `BACKUP_PRUNE_ENABLED=false`: no automatic deletion of older backups without opt-in.
   - `OFFSITE_RCLONE_REMOTE`: optional generic `rclone` sync (ideally to an encrypted `crypt` remote); `OFFSITE_PRUNE_ENABLED=false` by default.

```bash
# Preview without making changes
./scripts/backup_configs.sh --dry-run

# Create a local backup
./scripts/backup_configs.sh

# Mirror to a second mounted drive
MIRROR_DIR=/srv/media/backups MEDIA_DIR=/srv/media ./scripts/backup_configs.sh
```

> [!TIP]
> For off-site backups, use an encrypted `rclone crypt` remote — especially if you enable `BACKUP_INCLUDE_ENV=true`.

## Restore (`scripts/restore_from_backup.sh`)

Before modifying anything, the script validates:
- `gzip -t` archive integrity
- **Archive safety (fail-closed):** strictly rejects absolute paths, `..` traversal, symlinks, hardlinks, FIFOs, and device nodes
- Presence of `docker-compose.yml` and optional `MIN_SQLITE_DBS`
- `PRAGMA quick_check` (opened with `?mode=ro&immutable=1`) on every extracted SQLite snapshot; `-wal`/`-shm`/`-journal` sidecars are skipped during restore so clean snapshots are never overwritten or inflated by generated sidecars (verified against live SQLite databases in the clean-host E2E test)

In non-interactive mode without `--yes`, the script aborts safely. Mount canaries are created only with `--create-canary`, `.env` is restored only with `--restore-env`, and `data_states/*.json` only with `--restore-data-states`.

```bash
# Preview & full validation without modifying files
./scripts/restore_from_backup.sh --dry-run /path/to/mediaserver_configs_YYYYMMDD_HHMMSS.tar.gz

# Interactive restore (prompts before overwriting)
./scripts/restore_from_backup.sh /path/to/mediaserver_configs_YYYYMMDD_HHMMSS.tar.gz
```

After restoring:
1. Stop containers before relying on restored SQLite databases.
2. Verify `.env` (`chmod 600 .env`) and mount guards.
3. Run `docker compose config >/dev/null && docker compose up -d` (plus any chosen `--profile` flags).
4. Run `python3 scripts/healthcheck.py ...`.
