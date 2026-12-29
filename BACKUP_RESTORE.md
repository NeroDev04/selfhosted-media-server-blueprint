# Backup & Restore (`BACKUP_RESTORE.md`)

## Backup (`scripts/backup_configs.sh`)

The backup script creates consistent configuration and SQLite snapshots across Jellyfin and any enabled optional profiles without copying live databases unsafely:

1. Online snapshot of all discovered SQLite databases (`.db`, `.sqlite`, `.sqlite3`, skipping `logs.db`, symlinks, and cache directories in both `--dry-run` and real runs) under `CONFIG_DIR` via Python `sqlite3.Connection.backup()` with URL-encoded read-only URIs.
2. Integrity check of every snapshot using `PRAGMA quick_check` (fail-closed on error).
3. Archives `docker-compose.yml`, `compose/`, `scripts/`, `host/`, `README.md`, `requirements-banners.txt` (needed by `compose/media-sync.Dockerfile` even with `INSTALL_BANNERS=false`), `CONFIG_DIR` (excluding caches, logs, live DBs, media, `MediaCover`, `introskipper`, `recyclarr/resources`, `bazarr/backup`, `*arr/Backups`, Tailscale state, and skipping symlinks/special files so backups stay restore-safe — while intentionally keeping `subtitles*`, `plugins/*_*`, `plugins/configurations/`, and `maintainerr/ui*` so configs/subtitles/plugin data are never lost), and optional `DATA_DIR/*.json` (including `media_sync_state.json` when present).
4. Atomic `gzip -t` plus full pre-commit archive safety validation (rejects traversal/symlinks/special files, checks `docker-compose.yml` and `MIN_SQLITE_DBS`; warns when `MIN_SQLITE_DBS=0` — set `MIN_SQLITE_DBS=<count>` for production/migration backups so silent empty archives fail closed) **before** moving `.tmp` into place (`0600` file inside a `0700` directory; `.tmp` cleaned up on exit/error).
5. **Optional extensions (all disabled by default):**
   - `BACKUP_INCLUDE_ENV=false`: `.env` is **not** included by default (and symlinked `.env` is never archived).
   - `MIRROR_DIR`: mirrors the archive to a second drive with a fail-closed mount guard (`BACKUP_DEV != MIRROR_DEV`, `CONFIG_DEV != MIRROR_DEV`, and `DATA_DEV != MIRROR_DEV` when `MEDIA_DIR` is empty; distinct device ID on both `GUARD_BASE` and `MIRROR_DIR`, canary required, symlink refused; legitimate single-HDD layouts stay intact).
   - `BACKUP_PRUNE_ENABLED=false`: no automatic deletion of older backups without opt-in; retention days validated as positive integers (`>= 1`).
   - `OFFSITE_RCLONE_REMOTE`: optional generic `rclone` sync (ideally to an encrypted `crypt` remote) with remote-name/folder validation and post-upload `rclone lsf` presence verification before optional pruning; `OFFSITE_PRUNE_ENABLED=false` by default.

```bash
# Preview without making changes
./scripts/backup_configs.sh --dry-run

# Create a local backup
./scripts/backup_configs.sh

# Mirror to a second mounted drive
MIRROR_DIR=/srv/media/backups MEDIA_DIR=/srv/media ./scripts/backup_configs.sh

# Optional local offline encryption (AES-256 symmetric GPG)
gpg --symmetric --cipher-algo AES256 \
  -o /tmp/mediaserver_configs.tar.gz.gpg \
  ./runtime/backups/mediaserver_configs_YYYYMMDD_HHMMSS.tar.gz
# Copy the encrypted .gpg file to offline storage, then delete /tmp/mediaserver_configs.tar.gz.gpg
```

> [!TIP]
> For off-site backups, use an encrypted `rclone crypt` remote — especially if you enable `BACKUP_INCLUDE_ENV=true`. If scheduling backups via cron, restrict log permissions (`umask 077` or `chmod 600` on `backup.log`).

## Restore (`scripts/restore_from_backup.sh`)

Before modifying anything, the script validates:
- Safe target paths (rejects dangerous system roots such as `/`, `/etc`, `/usr`, `/var` and refuses symlinked `TARGET_DIR`, `CONFIG_DIR`, `DATA_DIR`, `BACKUP_DIR`, and `ARCHIVE`)
- `gzip -t` archive integrity
- **Archive safety (fail-closed):** strictly rejects absolute paths, `..` traversal, symlinks, hardlinks, FIFOs, and device nodes
- Presence of `docker-compose.yml` and optional `MIN_SQLITE_DBS`
- `PRAGMA quick_check` (opened with URL-encoded `?mode=ro&immutable=1`) on every extracted SQLite snapshot; `-wal`/`-shm`/`-journal` sidecars are skipped during restore so clean snapshots are never overwritten or inflated by generated sidecars (verified against live SQLite databases in the clean-host E2E test)
- **Running-container guard (fail-closed):** if `TARGET_DIR/docker-compose.yml` has running containers, `--dry-run` warns and apply mode refuses to overwrite live SQLite databases unless you stop the stack first or explicitly pass `--stop-containers`
- **No-follow atomic destination writes:** pre-checks every target path and SQLite sidecar for symlinks before writing a single byte, replaces files atomically via temp file + `os.replace`, and applies `chmod 600` only to restored `.env` and restored `data_states/*.json` files (never touching unrelated JSON files)
- **Subdirectory preservation & type-conflict guards (PR #81):** restores `compose/`, `scripts/`, and `host/` into their exact relative paths (preventing root flattening and same-name collisions like `README.md`), preserves POSIX modes (`0755`/`0644`), and rejects top-level staging symlinks and file/directory type conflicts in Phase 1 before writing a single byte.
- **Older archives without `requirements-banners.txt`:** backups created before PR #81 still restore cleanly (`requirements-banners.txt` is optional during restore). If you later run `docker compose build media-sync` from such a restored tree, copy `requirements-banners.txt` from the **exact matching repository version/commit** into `TARGET_DIR` first (do not mix versions).

In non-interactive mode without `--yes`, the script aborts safely. Mount canaries are created only with `--create-canary`, `.env` is restored only with `--restore-env` (skipped `.env` is explicitly reported in `--dry-run`), and `data_states/*.json` only with `--restore-data-states`.

```bash
# Preview & full validation without modifying files
./scripts/restore_from_backup.sh --dry-run /path/to/mediaserver_configs_YYYYMMDD_HHMMSS.tar.gz

# Interactive restore (prompts before overwriting; refuses if containers are running)
./scripts/restore_from_backup.sh /path/to/mediaserver_configs_YYYYMMDD_HHMMSS.tar.gz

# Explicit opt-in to stop running containers for TARGET_DIR before restoring
./scripts/restore_from_backup.sh --stop-containers /path/to/mediaserver_configs_YYYYMMDD_HHMMSS.tar.gz
```

After restoring:
1. Stop containers before relying on restored SQLite databases.
2. Verify `.env` (`chmod 600 .env`) and mount guards.
3. Run `docker compose config >/dev/null && docker compose up -d` (plus any chosen `--profile` flags).
4. Run `python3 scripts/healthcheck.py ...`.
