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

| Area | Layer | Status |
| :--- | :--- | :--- |
| Linux `x86_64`, Python `3.12` (stdlib), GNU Bash `5.2`, Docker Compose `v2.40+` | Unit / Validation | **Passed** (`run_tests.sh`, ShellCheck, base + 13 profiles / 20 services + 4 overlays) |
| `media-sync` container image (`INSTALL_FFMPEG=false` & `true`) | Hardened Container Smoke | **Passed** (`--read-only`, `cap_drop: ALL`, `no-new-privileges`, `--network none`) |
| Single-tier stack (`jellyfin`, `sabnzbd`, `prowlarr`, `radarr`, `sonarr`, `media-sync`) | Live Container E2E | **Passed** (bounded Jellyfin readiness polling, loopback-only, `:ro` media, live SQLite backup/restore) |
| Two-tier separate ext4 loopback disk (`jellyfin` + `media-sync`) | Live Container E2E | **Passed** (auto-detected device IDs, `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true`) |
| Optional media apps (`bazarr`, `seerr`, `maintainerr`, `proxy`/`caddy`) | Live Container E2E | **Passed** (`e2e-optional-profiles.yml`; `seerr`/`maintainerr` run as `PUID:PGID`, `maintainerr` `:ro` media, `caddy` `Caddyfile.example` validated + local `:80` proxy header check without external ACME) |
| `recyclarr:9.1.0` (`quality-profiles`) | CLI Smoke Only | **Passed CLI smoke** (`recyclarr recyclarr --version`/`--help`; **no live profile sync tested**) |
| Optional ops (`socket-proxy` GET-only, `beszel`, `dozzle`, `diun`, `autoheal`, `code-server`) | Live Container E2E | **Passed** (`e2e-optional-profiles.yml`; `POST /containers/create -> 405`, `code-server` fail-closed + disposable password; `beszel-agent` requires user hub key/token) |
| `bootstrap_stack.py --dry-run/--apply` + idempotency + live `media-sync` reads & SAB `set_speedlimit` | Live Local API E2E | **Passed** (`e2e-live-api.yml`, `tests/live_e2e_harness.py`; disposable keys, 0 indexers, Jellyfin 12 `MediaBrowser Token` auth, SABnzbd `host_whitelist` + runtime `speedlimit` restore) |
| `media-sync` active mutations (all 8 tasks, triple opt-in, protections, 500/401 & mount fail-closed) | HTTP Contract Integration | **Passed against local in-process HTTP servers** (`tests/test_media_sync_api_integration.py`, **not** live mutations against real upstream services) |
| `remote-cloudflare`, `remote-tailscale`, `beszel-agent` hub pairing | External Account | **Not tested** (require external tunnel/tailnet/hub credentials) |
| `arm64` / `aarch64`, macOS / Windows / Podman | Platform | **Not tested** (no runner/host runtime test here) |
| `gpu-intel`, `gpu-vaapi-generic`, `gpu-nvidia` | Hardware | **Syntax checked only** (no physical GPU on standard CI runners) |
| `cpu_thermal_limit.py` / `host/modprobe/*` / `host_maintenance.py --apply` | Host / Hardware | **Unit/fake-sysfs/fake-apt only** (not applied to live host OS/sensors) |
| Real Usenet providers, indexers, copyrighted/live downloads, live `*arr` media-file deletions | External / Destructive | **Intentionally excluded** (synthetic fixtures and disposable test objects only) |
