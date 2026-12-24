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
  jellyfin_config.py              Optional Jellyfin branding/CSS/dashboard configurator (plan hash + snapshot)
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
    sync_live_cards.py            Opt-in live-edited Discord progress cards (429/404 safe, https-only)
    sync_access.py                Opt-in explicit Jellyfin user policy sync (hash-gated + snapshots)
    sync_collections.py           Opt-in explicit Jellyfin BoxSet guardian (plan hash + snapshots)
    sync_media_ops.py             Claims, retry breaker, queue classifier, consistency, debounce
    sync_retention.py             Fail-closed 3-stage item & optional season-level retention planner
    sync_tasks.py                 13 opt-in task loops (all default false + triple opt-in) + Markdown summary
    sync_queue.py                 Throttle hysteresis, /proc/stat load, tuning diff, access audit
host/                             Commented OS templates (never auto-installed)
templates/                        Optional Caddy, Recyclarr starter, access-map example, init wrapper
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

## Functional Parity Matrix (Neutral Reference Capability vs. Public Blueprint)

| Functional Area (Neutral) | Status | Public Implementation / Notes |
| :--- | :--- | :--- |
| Live-updated Discord progress cards | **Implemented (opt-in)** | `sync_live_cards.py` (`MEDIA_SYNC_LIVE_CARDS_ENABLED=false`): neutral edit-in-place embeds, `minimize_data=true` default, redirect-free transport (`3xx` rejected), official Discord host allowlist, allowlisted `https://` poster hosts + DNS rebinding check, `429 Retry-After` + `5xx` backoff, `404` recovery, burst cap (`max_creates_per_cycle=2`), zero mentions/tokens. |
| Branded panorama/banner image rendering | **Excluded** | Omitted intentionally (static branded artwork / asset-heavy); neutral text/embed cards replace it. |
| Explicit user access synchronization | **Implemented (opt-in)** | `sync_access.py` (`MEDIA_SYNC_ENABLE_ACCESS_SYNC=false`): explicit JSON map, rejects wildcards/duplicates/unknown folders/admin edits/global grants, requires `plan_sha256` bound to `server_id` + `user_id` + previous & desired policy (with expiry & pre-write re-check), persists `previous_policy` snapshot atomically before write, reports `partial_failure`. |
| Read-only least-privilege access audit | **Implemented** | `sync_queue.audit_user_access()` flags `EnableAllFolders` / `IsAdministrator` for non-service accounts. |
| Client-specific homescreen YAML sync / custom boxset purge | **Implemented (generic BoxSet)** / Excluded (client YAML) | `sync_collections.py` (`MEDIA_SYNC_ENABLE_COLLECTION_SYNC=false`, `templates/media-sync/collections-policy.example.json`) handles explicit `BoxSet` groupings with `plan_sha256` & pre-write snapshots (never deletes media files); proprietary client homescreen YAML stays excluded. |
| Cross-service deletion & Seerr request sync | **Implemented (opt-in)** | `run_deletion_sync_task` (`MEDIA_SYNC_ENABLE_DELETION_SYNC=false`, `MEDIA_SYNC_DELETION_SYNC_SEERR_REQUESTS=false`): triple opt-in + `plan_sha256` bound to exact service/URL/ID/provider-ID/path/action/requests + expiry + cap + favorite/stream/download/duplicate-title/symlink guards + pre-delete re-check + atomic `recovery_log` written before removal (**metadata & request recovery only, NOT media-file backup**). |
| Favorite-to-tag protection sync | **Implemented (opt-in)** | `run_favorite_sync_task` propagates Jellyfin favorites to protected Radarr/Sonarr tags. |
| Maintainerr exclusion guard (tags, import age, episode favorites) | **Implemented (opt-in)** | `run_maintainerr_guard_task` protects tagged items, recently imported items (`MEDIA_SYNC_MAINTAINERR_MIN_AGE_DAYS=60`), and series with favorited episodes. |
| Auto-import scan for completed queue items | **Implemented (opt-in)** | `run_auto_import_task` triggers `DownloadedMoviesScan`/`DownloadedEpisodesScan` when settled and `mount_ok=true`. |
| Blocked-queue `ManualImport` fallback | **Implemented (opt-in)** | `run_force_import_task` (`MEDIA_SYNC_ENABLE_FORCE_IMPORT=false`): path-containment, symlink, sample, size, and unique-candidate checks before `ManualImport`. |
| Orphaned download alias-match `ManualImport` | **Implemented (opt-in)** | `run_orphan_alias_import_task` (`MEDIA_SYNC_ENABLE_ORPHAN_IMPORT=false`): settled, non-symlink, same-device, active-queue-excluded, strictly single library match (`match_orphan_candidate`) + containment check. |
| Queue auto-healing & retry circuit breaker | **Implemented (opt-in)** | `run_queue_healing_task` + `RetryCircuitBreaker` (grace period, cooldown, lockout). |
| Backlog search (missing monitored items) | **Implemented (opt-in)** | `run_backlog_search_task` with retry budget & per-cycle cap. |
| Unfound-movie one-time alert monitor | **Implemented (opt-in, read-only)** | `run_unfound_movies_task` (`MEDIA_SYNC_ENABLE_UNFOUND_MOVIES=false`, grace `7200s`), deduplicated in `state.json`, clears when resolved. |
| Failed request healing (Seerr) | **Implemented (opt-in)** | `run_request_healing_task` retries failed Seerr requests within retry budget. |
| Dynamic downloader bandwidth throttling | **Implemented (opt-in)** | `sync_queue.plan_throttle_tier` + live `set_speedlimit` hysteresis (`SAB_THROTTLE_ENABLED=false`). |
| Sequential episode priority & deleted-title slot purge | **Implemented (opt-in)** | `run_sab_queue_control_task` (`MEDIA_SYNC_ENABLE_SAB_QUEUE_CONTROL=false`, purge additionally requires `MEDIA_SYNC_SAB_PURGE_DELETED=true`, readable libraries, **absence from `live_library_titles`**, and `max_purges=3`). |
| Startup downloader misc config tuning | **Implemented (opt-in)** | Read-only `compute_tuning_diff` by default; `run_sab_tuning_apply_task` (`MEDIA_SYNC_ENABLE_SAB_TUNING_APPLY=false`) writes `sab_tuning_backup` before mutating. |
| Staging cleanup (`complete/` & `incomplete/`) | **Implemented (opt-in)** | `run_usenet_cleanup_task` age-gated, non-symlink, containment-checked, fail-closed on missing queue/mount. Orphaned SABnzbd slot guessing without explicit deletion records is omitted. |
| 3-stage storage retention safeguards (`80/90/95%`) | **Implemented** | `sync_retention.py` hysteresis planner, favorite/tag/stream/API/mount fail-closed guards, triple opt-in + JIT write probe. |
| Season-level retention pruning inside one series | **Implemented (opt-in, proposal-only)** | `plan_season_retention_actions` (`MEDIA_SYNC_RETENTION_SEASON_LEVEL=false`): protects latest season, tags, active streams, and favorited episodes; never deletes files directly. |
| Backup, SQLite integrity, mirror, optional `rclone`, restore | **Implemented** | `backup_configs.sh`, `restore_from_backup.sh` (tar-slip/symlink/sidecar safe, `.env` excluded by default). |
| Monitoring, update collector, host maintenance, thermal limiter | **Implemented (opt-in)** | `monitoring`, `updates`, `container_update_report.py`, `host_maintenance.py`, `cpu_thermal_limit.py`. |
| Custom Jellyfin UI themes, binary patches & private XML presets | **Generic alternative implemented** / Private assets excluded | `scripts/jellyfin_config.py` + neutral `templates/jellyfin/branding-profile.example.json` & `custom-theme.example.css` (MIT, zero external URLs) handle API-driven branding/CSS/dashboard settings safely; unlicensed themes and binary patches (`seerr-patches`) stay excluded. |
| Language-specific quality-profile YAMLs & indexer/provider presets | **Generic starter skeletons implemented** / Vendor presets excluded | Neutral English skeletons `templates/recyclarr/radarr-hd-bluray-web.yml.example` & `sonarr-hd-bluray-web.yml.example` (no keys or bundled TRaSH IDs); add authorized sources locally via official docs. |

### Rollback & Recovery Artifacts (`media_sync_state.json`, mode `0600`)

- **`access_snapshots`**: stores up to 20 `previous_policy` objects (including `server_id` and `user_id`) persisted **atomically before** `access_sync` modifies a Jellyfin user. Call `build_access_rollback_plan(snapshot)` for a dry-run rollback preview, then POST `previous_policy` back to `/Users/{user_id}/Policy` (or revert in the Jellyfin Dashboard).
- **`recovery_log`**: stores up to 100 removed-item metadata records (`scope: "metadata_only"`, IDs, title, path, `tmdbId`/`tvdbId`/`imdbId`, quality profile, root folder, timestamp) persisted **atomically before** `deletion_sync` removes an ARR library entry (`deleteFiles=false`). **Important:** `recovery_log` does **NOT** back up, quarantine, or restore deleted media files — use separate storage backups for media files.
- **`collections_snapshots`**: stores up to 20 removed BoxSet metadata records (`scope: "collection_metadata_only"`, `server_id`, `id`, `name`, timestamp) persisted **atomically before** `sync_collections.py` removes a verified `BoxSet` grouping (underlying media files stay untouched).
- **`sab_tuning_backup`**: stores original SABnzbd `misc` values before `sab_tuning_apply` updates them; restore via SABnzbd UI or `mode=set_config&section=misc`.

## Verified vs. Unverified Status

| Area | Layer | Status |
| :--- | :--- | :--- |
| Linux `x86_64`, Python `3.12` (stdlib), GNU Bash `5.2`, Docker Compose `v2.40+` | Unit / Validation | **Passed** (`run_tests.sh`, 81/81 tests, ShellCheck, base + 13 profiles / 20 services + 4 overlays) |
| `media-sync` container image (`INSTALL_FFMPEG=false` & `true`) | Hardened Container Smoke | **Passed** (`--read-only`, `cap_drop: ALL`, `no-new-privileges`, `--network none`) |
| Single-tier stack (`jellyfin`, `sabnzbd`, `prowlarr`, `radarr`, `sonarr`, `media-sync`) | Live Container E2E | **Passed** (bounded Jellyfin readiness polling, loopback-only, `:ro` media, live SQLite backup/restore) |
| Two-tier separate ext4 loopback disk (`jellyfin` + `media-sync`) | Live Container E2E | **Passed** (auto-detected device IDs, `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true`) |
| Optional media apps (`bazarr`, `seerr`, `maintainerr`, `proxy`/`caddy`) | Live Container E2E | **Passed** (`e2e-optional-profiles.yml`; `seerr`/`maintainerr` run as `PUID:PGID`, `maintainerr` `:ro` media, `caddy` `Caddyfile.example` validated + local `:80` proxy header check without external ACME) |
| `recyclarr:9.1.0` (`quality-profiles`) | CLI Smoke Only | **Passed CLI smoke** (`recyclarr recyclarr --version`/`--help`; **no live profile sync tested**) |
| Optional ops (`socket-proxy` GET-only, `beszel`, `dozzle`, `diun`, `autoheal`, `code-server`) | Live Container E2E | **Passed** (`e2e-optional-profiles.yml`; `POST /containers/create -> 405`, `code-server` fail-closed + disposable password; `beszel-agent` requires user hub key/token) |
| `bootstrap_stack.py --dry-run/--apply` + idempotency + live `media-sync` reads, **Jellyfin 12 `/Startup/Configuration` readiness + `access_sync` apply/idempotency/rollback + `/Branding/Configuration` apply/snapshot/rollback + `sync_collections.py` preview**, Radarr `unfound_movies` read, SAB tuning preview & runtime `set_speedlimit` | Live Local API E2E | **Passed** (`e2e-live-api.yml`, `tests/live_e2e_harness.py`; disposable keys, 0 indexers, Jellyfin 12 `MediaBrowser Token` auth, static `map_sha256` rejected, atomic snapshot persisted, SABnzbd `host_whitelist` + runtime `speedlimit` restore) |
| `media-sync` active mutations (14 task loops incl. `sync_collections` `DELETE`, `orphan_import` `ManualImport`, `jellyfin_config.py` system/CSS paths, proposal-only season retention, live Discord progress cards, drift/expiry/cap/partial-failure paths, 429/404/5xx/401 & mount fail-closed) | HTTP Contract Integration | **Passed against local in-process HTTP servers** (`tests/test_media_sync_api_integration.py`, `tests/test_live_cards.py`, `tests/test_access_sync.py`, `tests/test_parity_tasks.py`, `tests/test_jellyfin_config_and_collections.py`, `tests/test_season_retention_and_orphan_import.py` — **not** live mutations against real upstream services) |
| Live Discord webhook delivery, `remote-cloudflare`, `remote-tailscale`, `beszel-agent` hub pairing | External Account | **Not tested** (require external webhook/tunnel/tailnet/hub credentials) |
| `arm64` / `aarch64`, macOS / Windows / Podman | Platform | **Not tested** (no runner/host runtime test here) |
| `gpu-intel`, `gpu-vaapi-generic`, `gpu-nvidia` | Hardware | **Syntax checked only** (no physical GPU on standard CI runners) |
| `cpu_thermal_limit.py` / `host/modprobe/*` / `host_maintenance.py --apply` | Host / Hardware | **Unit/fake-sysfs/fake-apt only** (not applied to live host OS/sensors) |
| Real Usenet providers, indexers, copyrighted/live downloads, live `*arr` media-file deletions | External / Destructive | **Intentionally excluded** (synthetic fixtures and disposable test objects only) |
