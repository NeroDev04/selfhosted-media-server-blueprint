# Architecture & Compatibility

## Design Principles

1. **Minimal core, optional extensions:** Only `jellyfin` runs by default on `127.0.0.1:8096`. Additional services are enabled only via explicit Compose profiles (`--profile`) or overlays (`-f compose/<file>.yml`).
2. **Hardware independence:** No fixed CPU core counts, GPU drivers, USB vendor IDs, `fstab` paths, hostnames, or RAM/CPU budgets are enforced.
3. **Fail-closed operation:** Missing mount canaries, shared device IDs (when separation is required), unsafe backup archives, missing secrets in opt-in profiles, or empty APT trusted-origin allowlists abort safely.
4. **Read-only defaults:** Maintenance, audit, update, and health check scripts leave media, containers, and host configuration untouched by default.

## Modular Layout

```text
docker-compose.yml              Core service (Jellyfin) + opt-in profiles
compose/                        Optional GPU and thermal overlays
scripts/
  require_mount_entrypoint.sh   Fail-closed mount & canary guard
  backup_configs.sh             Online SQLite backup + optional mirror/rclone
  restore_from_backup.sh        Tar-slip/symlink-safe restore + quick_check
  docker_maintenance.sh         Disk audit + opt-in Docker prune (dry-run default)
  container_update_report.py    Read-only registry report + deduplicated digest
  host_maintenance.py           Optional APT/reboot helper (dry-run default)
  cpu_thermal_limit.py          Optional Linux cpufreq limiter (dry-run default)
  diun_collect.sh               POSIX-sh JSONL collector for Diun
  setup_host.sh                 Opt-in directory/host setup (dry-run default)
  healthcheck.py                Read-only host/mount/HTTP health check
  media_audit.py                Read-only media organization & ffprobe check
  run_tests.sh                  Isolated test & syntax runner
  toolkit/                      Pure stdlib helpers (HTTP, state, storage, media, notify)
host/                           Commented OS templates (not auto-installed)
templates/                      Optional container init examples
tests/                          Isolated tests using synthetic fixtures only
```

## Storage Model

The template separates paths configurably:
- `CONFIG_DIR`: persistent container configuration and databases (recommended: local SSD)
- `DATA_ROOT`: base/canary directory for runtime checks
- `MEDIA_DIR`: own/lawfully obtained media (recommended: dedicated drive/NAS mount, mounted `:ro,rslave` into Jellyfin)
- `TRANSCODE_DIR`: temporary transcoding cache (optional SSD/tmpfs depending on available RAM)
- `BACKUP_DIR` & optional `MIRROR_DIR`: local backup directory and optional mirror on a second physical drive

`MEDIA_DIR` is mounted **read-only** (`:ro,rslave`) into Jellyfin by default so the media server cannot alter or delete original files.

## Verified vs. Unverified Platforms

| Area | Status |
| :--- | :--- |
| Linux `x86_64` | Tests, syntax checks & `docker compose config` executed |
| Python `3.12.3` (stdlib only) | Executed & tested |
| GNU Bash `5.2.21` / `sh` | Executed & tested |
| Docker Compose `v2.40.3` | Configuration validation executed |
| `arm64` / `aarch64` | **Not runtime-tested** — test image compatibility & performance locally |
| macOS / Windows / Podman | **Not tested** — GNU `tar` options & Linux `stat`/sysfs differ |
| Hardware transcoding (`compose/gpu-*.yml`) | **Syntax checked only** — test GPU passthrough on target host |
| `cpu_thermal_limit.py` / `host/modprobe/*` | Unit-tested with fake sysfs; **not tested on real target hardware** |
| Pinned container images | References checked read-only via registry APIs; **no live pull** |
