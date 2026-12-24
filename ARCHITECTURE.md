# Architecture & Compatibility

## Design Principles

1. **Minimal default core, full modular opt-in:** Running `docker compose up -d` starts only `jellyfin` on `127.0.0.1:8096`. Every other subsystem (Usenet tools, library management, requests, retention rules, automation daemon, monitoring, updates, remote access, IDE) is isolated in an explicit Compose profile.
2. **Hardware & path independence:** CPU/RAM limits (`deploy.resources` or Compose limits), UID/GID, timezone, storage paths, GPU drivers, and maintenance windows are configurable via `.env`.
3. **Fail-closed safety:** Missing mount canaries, shared device IDs (when separation is enforced), missing or malformed API data, unsafe backup archives, and empty APT trusted-origin allowlists all abort safely instead of guessing or deleting.
4. **Dry-run & read-only by default:** Setup, maintenance, audit, update-report, and `media-sync` tools make zero destructive changes without explicit local opt-in flags.
5. **No bundled third-party assets:** Upstream containers, themes, patches, and quality-profile YAMLs are never redistributed here; only pinned image references and official documentation links are included.

## Repository Layout

```text
docker-compose.yml                Core Jellyfin + 13 modular opt-in profiles (20 services)
compose/
  media-sync.Dockerfile           Minimal stdlib-only container build for media-sync
  gpu-intel.yml                   Optional Intel VA-API/QSV overlay (syntax checked)
  gpu-vaapi-generic.yml           Optional generic /dev/dri VA-API overlay
  gpu-nvidia.yml                  Optional NVIDIA example overlay (untested)
  thermal-linux-example.yml       Optional Linux cpufreq/hwmon thermal limiter
scripts/
  setup_wizard.py                 Guided English setup wizard (dry-run, auto-sizing, device detection)
  bootstrap_stack.py              Optional local API wiring helper (dry-run default, no indexers)
  media_sync.py                   Modular media management daemon (dry-run default)
  require_mount_entrypoint.sh     Fail-closed mount & canary guard
  backup_configs.sh               Online SQLite backup + optional mirror/rclone
  restore_from_backup.sh          Tar-slip/symlink-safe restore + quick_check
  docker_maintenance.sh           Disk audit + opt-in Docker prune (dry-run default)
  container_update_report.py      Read-only registry report + deduplicated digest
  host_maintenance.py             Optional APT/reboot helper (dry-run default)
  cpu_thermal_limit.py            Optional Linux cpufreq limiter (dry-run default)
  diun_collect.sh                 POSIX-sh deduplicating JSONL collector for Diun
  setup_host.sh                   Opt-in directory/host setup (dry-run default)
  healthcheck.py                  Read-only host/mount/HTTP health check
  media_audit.py                  Read-only media organization & ffprobe audit
  run_tests.sh                    Isolated test & syntax runner
  toolkit/
    http_client.py                Stdlib HTTP client, retry/backoff, secret masking
    state.py                      Atomic JsonStore (SHA-256 dirty check, fsync timing)
    storage.py                    Fail-closed StorageGuard & read-only disk helpers
    media_check.py                Junk detection & optional ffprobe validation
    media_titles.py               Title normalization, sequel-safe match, SxxEyy/Staffel
    media_server_checks.py        Read-only Jellyfin playability & session helpers
    notify.py                     Optional generic JSON / Discord webhook sender
    sync_config.py                SyncSettings + invariant validation
    sync_clients.py               Optional Jellyfin/Sonarr/Radarr/SAB/Seerr/Maintainerr clients
    sync_cards.py                 Neutral event/progress cards, Markdown, dedup tracker
    sync_media_ops.py             Claims, retry breaker, queue classifier, consistency, debounce
    sync_retention.py             Fail-closed 3-stage hysteresis retention planner
    sync_tasks.py                 8 opt-in task loops (all default false + triple opt-in) + Markdown summary
    sync_queue.py                 Throttle hysteresis, /proc/stat load, tuning diff, access audit
host/                             Commented OS templates (never auto-installed)
templates/                        Optional Caddy, Recyclarr starter, and init wrapper examples
tests/                            Isolated tests with synthetic fixtures only
```

## Storage Model

- `CONFIG_DIR`: persistent app databases and configuration (SSD recommended).
- `DATA_ROOT`: canary directory and `media-sync` state file (`media_sync_state.json`).
- `MEDIA_DIR`: own or lawfully authorized media library (dedicated drive/NAS recommended).
  - Mounted **read-only** (`:ro,rslave`) into `jellyfin`, `maintainerr`, and `media-sync`.
  - Mounted read-write only into opt-in management/downloader profiles (`usenet`, `media-management`) so they can import files locally.
- `TRANSCODE_DIR`: temporary Jellyfin transcoding cache.
- `BACKUP_DIR` & optional `MIRROR_DIR`: local backup storage and optional second-device mirror.

## Automation (`media-sync`) Safety Flow

1. Validates environment invariants (`--config-check`).
2. Checks mount canary and separate-device integrity (`StorageGuard`).
3. Queries only configured services; errors in one service are isolated and recorded without crashing other checks.
4. Builds read-only queue classifications, retry-budget proposals, consistency findings, tuning diffs, and neutral deduplicated event/progress cards.
5. Evaluates 3-stage retention thresholds (`80→75%`, `90→85%`, `95→92%`):
   - **Blocked (fail-closed)** if mount guard fails or any required API dataset is missing/invalid.
   - Protects configured tags (`keep`, `favorite`, `protected`, …), favorites (even in stage 3 unless explicitly overridden), active streams, exclusions, and minimum retention/inactivity windows.
   - Emits proposals only unless **both** `MEDIA_SYNC_DRY_RUN=false` + `--apply` **and** `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true` are set **and** `StorageGuard.jit_write_probe()` succeeds.

## Verified vs. Unverified Status

| Area | Status |
| :--- | :--- |
| Linux `x86_64` | Full isolated unit/integration suite & `docker compose config` passed |
| Python `3.12.3` (stdlib only) | Executed & tested |
| GNU Bash `5.2.21` / `sh` | Executed & tested |
| Docker Compose `v2.40.3` | Base + all 13 profiles + all 4 overlays validated |
| All 20 pinned image tags/digests | Verified read-only via Docker Hub / GHCR APIs (no pulls) |
| Clean-host single-tier E2E (`ubuntu-latest`) | `jellyfin`, `sabnzbd`, `prowlarr`, `radarr`, `sonarr`, `media-sync` healthy; loopback-only; read-only `/data/media`; live SQLite backup/restore |
| Clean-host two-tier E2E (`ubuntu-latest`) | Loopback ext4 disk auto-detected; `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true`; `jellyfin` + `media-sync` healthy; `healthcheck.py` OK |
| `arm64` / `aarch64` | **Not runtime-tested** (upstream manifests exist for multi-arch tags checked) |
| macOS / Windows / Podman | **Not tested** (GNU `tar` options & Linux `stat`/sysfs differ) |
| GPU transcoding overlays | **Syntax checked only** |
| `cpu_thermal_limit.py` / `host/modprobe/*` | Unit-tested with fake sysfs only |
| `media_sync.py` live mode | Tested against local synthetic HTTP servers; **not tested against live apps** |
| `host_maintenance.py --apply` | Unit-tested with fake `apt` simulation; **not tested on live `apt`** |
