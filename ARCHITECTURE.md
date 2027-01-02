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
requirements-banners.txt          Optional pinned Pillow dependency for modern PNG banners (backed up since PR #81)
compose/
  media-sync.Dockerfile           Minimal stdlib-only container build for media-sync
  gpu-intel.yml                   Optional Intel VA-API/QSV overlay (syntax checked)
  gpu-vaapi-generic.yml           Optional generic /dev/dri VA-API overlay
  gpu-nvidia.yml                  Optional NVIDIA example overlay (untested)
  thermal-linux-example.yml       Optional Linux cpufreq/hwmon thermal limiter
  integrity-hooks.yml             Optional opt-in SABnzbd/ARR EBML integrity hooks overlay
scripts/
  install.py                      Guided Linux installer CLI & non-interactive JSON interface (dry-run default)
  web_panel.py                    Optional loopback-only Web Control Panel (plan-only default; opt-in --enable-apply; stdlib, no CDN)
  web_panel_static/               Self-contained HTML/CSS/JS frontend (strict CSP, DE/EN live toggle)
  setup_wizard.py                 Guided English setup wizard (retained; core helpers reused by installer_core.py)
  bootstrap_stack.py              Optional local API wiring helper v2 (dry-run default, no indexers, O_NOFOLLOW key discovery)
  update_stack.py                 Controlled digest-pinned CLI updater (dry-run default, verified backup, --no-deps, rollback guide)
  jellyfin_config.py              Optional Jellyfin branding/CSS/dashboard configurator (plan hash + snapshot)
  recyclarr_presets.py            Optional Recyclarr v9 TRaSH profile-ID reference generator (dry-run, hash-bound apply)
  media_sync.py                   Modular media management daemon (dry-run default, graceful throttle/pause restore)
  season_quarantine.py            CLI for reversible season quarantine restore/resume/hash-gated purge (dry-run default)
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
  media_integrity_guard.py        Opt-in stdlib EBML/size integrity guard & log/OOM watcher (zero deletions)
  sab_integrity_hook.py           Opt-in SABnzbd 5.2+ pre-import EBML hook (writes .media_integrity_blocked)
  arr_post_import_hook.sh         Opt-in POSIX sh Radarr/Sonarr post-import check (JSONL event log)
  run_tests.sh                    Isolated test & syntax runner
  toolkit/
    bootstrap_presets.py          Opt-in safe first-run presets for Radarr 7.x / Sonarr 4.x / SABnzbd 5.x / Bazarr 1.x (0600 backup, defaults only)
    http_client.py                Stdlib HTTP client, retry/backoff, secret masking
    installer_core.py             Pure stdlib installer engine (schema validation, plan JSON, atomic 0600 apply, flock + recovery journal)
    installer_doctor.py           Strictly read-only CLI doctor (compose ps, mounts, secret presence, local HTTP checks)
    installer_i18n.py             Centralized DE/EN translation catalog loader
    installer_i18n_de.json        German translation catalog
    installer_schema.json         Versioned machine-readable installer schema (v1.0.0; zero secrets)
    state.py                      Atomic JsonStore (SHA-256 dirty check, fsync timing)
    storage.py                    Fail-closed StorageGuard, read-only snapshot_identity(), and disk helpers
    scan_guard.py                 Opt-in storage-outage scan guard (identity pinning, hysteresis, Jellyfin RefreshLibrary pause/restore)
    media_check.py                Junk detection & optional ffprobe validation
    media_titles.py               Title normalization, sequel-safe match, SxxEyy/Staffel
    media_server_checks.py        Read-only Jellyfin playability & session helpers
    notify.py                     Optional generic JSON / Discord webhook sender
    sync_config.py                SyncSettings + invariant validation
    sync_clients.py               Optional Jellyfin/Sonarr/Radarr/SAB/Seerr/Maintainerr clients
    sync_banners.py               Opt-in composite cinema/storage/status PNG banner renderer (requires pillow==13.1.0)
    sync_cards.py                 Neutral event/progress cards, Markdown, dedup tracker
    sync_first_import_scan.py     One-time post-first-import Jellyfin refresh initializer (dry-run respected)
    sync_live_cards.py            Opt-in live-edited Discord progress cards (429/404 safe, https-only)
    sync_pipeline_cards.py        Grouped series+season & movie pipeline live cards (modern/classic styles)
    sync_access.py                Opt-in explicit Jellyfin user policy sync (hash-gated + snapshots)
    sync_collections.py           Opt-in explicit Jellyfin BoxSet guardian (plan hash + snapshots)
    sync_media_ops.py             Claims, retry breaker, queue classifier, consistency, debounce
    sync_auto_retention.py        Opt-in automatic 3-stage permanent retention (no extra quarantine wait, immediate disk reclamation)
    sync_retention.py             Fail-closed 3-stage item & optional proposal-only season-level retention planner
    sync_season_quarantine.py     Opt-in reversible same-device season quarantine, restore, resume & hash-gated purge
    sync_tasks.py                 14 opt-in task loops (all default false + triple opt-in) + Markdown summary
    sync_queue.py                 Throttle hysteresis, /proc/stat load, tuning diff, access audit
host/                             Commented OS templates (incl. cpu-thermal-limit.service.example; never auto-installed)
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

## Complete Functional Parity Matrix (Independent Static Source Inventory)

| Functional Area (Neutral) | Status | Module / Template | Tests / Concrete Reason for Exclusion |
| :--- | :--- | :--- | :--- |
| Core streaming & default loopback posture | **Complete** | `docker-compose.yml`, `scripts/require_mount_entrypoint.sh` | `test_compose_and_env.py`, `test_scripts.py`, Single-/Two-Tier E2E |
| Optional Compose services (19 mirrored + Caddy) | **Complete** | `docker-compose.yml` (13 profiles / 20 services), `templates/caddy/` | `test_compose_and_env.py`, `e2e-optional-profiles.yml` (`beszel-agent`, `remote-*` require external keys/tunnels) |
| Guided setup & hardware auto-sizing | **Complete** | `scripts/install.py`, `scripts/toolkit/installer_core.py`, `scripts/toolkit/installer_schema.json`, `scripts/setup_wizard.py`, `scripts/setup_host.sh` | `test_installer.py`, `test_setup_wizard.py`, `test_scripts.py`, Clean-Host E2E |
| Local Web Control Panel (plan-only default; opt-in `--enable-apply`) | **Complete** | `scripts/web_panel.py`, `scripts/web_panel_static/` (reuses `installer_schema.json`, `installer_core.py`, `installer_i18n.py`, `bootstrap_stack.py`) | `test_web_panel.py`, `web-panel-apply-e2e`, `e2e-live-api.yml` (loopback, auth, CSRF/Host/Origin, CSP, DE/EN, plan parity, non-mutation default, nonce/`plan_sha256`-gated apply/start/bootstrap; zero stop/down/prune/update/Docker-socket routes) |
| Automated local API wiring & opt-in first-run presets (0 indexers / 0 servers) | **Complete** | `scripts/bootstrap_stack.py`, `scripts/toolkit/bootstrap_presets.py` | `test_bootstrap_stack.py`, `test_bootstrap_presets.py`, `test_web_panel.py`, `live_e2e_harness.py` |
| Live-updated Discord progress cards | **Complete (opt-in)** | `sync_live_cards.py` (`MEDIA_SYNC_LIVE_CARDS_ENABLED=false`) | `test_live_cards.py` (in-process HTTP contract only; zero real webhooks) |
| Neutral event/progress cards & dedup | **Complete** | `sync_cards.py`, `notify.py` | `test_media_sync.py`, `test_toolkit.py` |
| Generic composite cinema/storage/status banner PNGs | **Complete (opt-in)** | `sync_banners.py`, `requirements-banners.txt` (`MEDIA_SYNC_INSTALL_BANNERS=false`) | `test_cinema_banners.py`, hardened `INSTALL_BANNERS=true` container smoke on native `amd64`/`arm64`; private branded assets remain excluded |
| Explicit Jellyfin user access sync | **Complete (opt-in)** | `sync_access.py`, `templates/media-sync/access-map.example.json` | `test_access_sync.py`, `live_e2e_harness.py` (live Jellyfin 12 apply/idempotency/rollback) |
| Least-privilege access audit (read-only) | **Complete** | `sync_queue.audit_user_access()` | `test_media_sync.py` |
| Seerr role-specific user-permission sync | **Excluded** | Omitted intentionally | Private multi-user role/account policy; configure locally inside Seerr |
| Jellyfin BoxSet/Collection guardian | **Complete (opt-in)** | `sync_collections.py`, `templates/media-sync/collections-policy.example.json` | `test_jellyfin_config_and_collections.py`, `live_e2e_harness.py` (live `BoxSet` removal preserving synthetic Movie + `.mp4`) |
| Client-specific homescreen YAML sync | **Excluded** | Omitted intentionally | Proprietary third-party client schema/assets |
| Cross-service deletion & Seerr request sync | **Complete (opt-in)** | `sync_tasks.run_deletion_sync_task` (`deleteFiles=false`) | `test_sync_tasks.py`, `test_media_sync_api_integration.py` (HTTP contract only; `recovery_log` is metadata/request-only) |
| Favorite-to-tag protection sync (+ optional bidirectional) | **Complete (opt-in)** | `sync_tasks.run_favorite_sync_task` (`MEDIA_SYNC_FAVORITE_SYNC_REMOVE_UNFAVORITED=false`) | `test_sync_tasks.py`, `test_media_sync_api_integration.py`, `test_auto_retention.py` (fail-closed on missing favorites API) |
| Maintainerr exclusion guard (tags/age/ep-favs) | **Complete (opt-in)** | `sync_tasks.run_maintainerr_guard_task`, `sync_clients.MaintainerrClient.collections()` | `test_sync_tasks.py`, `test_parity_tasks.py`, `test_season_quarantine.py` |
| Auto-import scan for completed items | **Complete (opt-in)** | `sync_tasks.run_auto_import_task` | `test_sync_tasks.py`, `test_media_sync_api_integration.py` (HTTP contract only) |
| Blocked-queue `ManualImport` fallback | **Complete (opt-in)** | `sync_tasks.run_force_import_task` | `test_parity_tasks.py`, `live_e2e_harness.py` (live Radarr `manualimport` GET) |
| Orphaned download alias-match `ManualImport` | **Complete (opt-in)** | `sync_tasks.run_orphan_alias_import_task` | `test_season_retention_and_orphan_import.py` (HTTP contract only) |
| Queue auto-healing & retry circuit breaker | **Complete (opt-in)** | `sync_tasks.run_queue_healing_task`, `sync_media_ops.RetryCircuitBreaker` | `test_sync_tasks.py`, `test_media_sync.py` |
| Backlog search (missing monitored items) | **Complete (opt-in)** | `sync_tasks.run_backlog_search_task` | `test_sync_tasks.py`, `test_media_sync_api_integration.py` (HTTP contract only) |
| Unfound-movie one-time alert monitor | **Complete (opt-in, RO)** | `sync_tasks.run_unfound_movies_task` (skips unreleased/announced/`queued_movie_ids`) | `test_parity_tasks.py`, `test_auto_retention.py`, `live_e2e_harness.py` (live Radarr read) |
| Failed request healing (Seerr) | **Complete (opt-in)** | `sync_tasks.run_request_healing_task` | `test_sync_tasks.py`, `test_media_sync_api_integration.py` (HTTP contract only) |
| Dynamic SABnzbd throttling + idle reconcile + shutdown restore | **Complete (opt-in)** | `sync_queue.plan_throttle_tier`, `DownloaderClient.is_throttled()`, `media_sync.MediaSyncRuntime` | `test_media_sync.py`, `test_season_quarantine.py`, `test_auto_retention.py`, `live_e2e_harness.py` (live `speedlimit` + restore) |
| Sequential episode priority & safe slot purge | **Complete (opt-in)** | `sync_tasks.run_sab_queue_control_task` | `test_parity_tasks.py`, `live_e2e_harness.py` (live dry-run + `pause`/`resume`) |
| Startup SABnzbd misc tuning apply + backup | **Complete (opt-in)** | `sync_tasks.run_sab_tuning_apply_task`, `sync_clients.DownloaderClient.set_misc_config()` (SABnzbd 5.x response fix) | `test_parity_tasks.py`, `test_season_quarantine.py`, `live_e2e_harness.py` (live 5.2.0 apply/restore of 4 keys) |
| Staging cleanup (`complete/` & `incomplete/`) | **Complete (opt-in)** | `sync_tasks.run_usenet_cleanup_task` | `test_sync_tasks.py`, `test_parity_tasks.py` |
| Emergency blind download wipe (`emergency()`) | **Excluded** | Omitted intentionally | Unsafe blind deletion without confirmation/quarantine |
| 3-stage storage retention safeguards (`80/90/95%`, incl. opt-in auto mode) | **Complete (opt-in)** | `sync_retention.py`, `sync_auto_retention.py` | `test_media_sync.py`, `test_auto_retention.py` (day-59/60, upgrade-safe initial import with NO fallback, Stage-2 watched-first, Stage-3 SAB pause/resume, binge guard, max 1/cycle, `allowed_roots`, `CONFIRM_IRREVERSIBLE`) |
| Season-level retention (proposal + reversible quarantine) | **Complete (opt-in)** | `sync_retention.py`, `sync_season_quarantine.py`, `scripts/season_quarantine.py` | `test_season_quarantine.py`, `test_season_retention_and_orphan_import.py`, `live_e2e_harness.py` (hybrid real-fs + live Jellyfin; disk NOT freed until manual hash-gated purge) |
| Backup, SQLite integrity, mirror, `rclone`, restore | **Complete** | `scripts/backup_configs.sh`, `scripts/restore_from_backup.sh` | `test_backup_restore.py`, Clean-Host E2E |
| Monitoring, Diun report, Docker/host maintenance | **Complete (opt-in)** | `container_update_report.py`, `host_maintenance.py`, `docker_maintenance.sh`, `diun_collect.sh` | `test_maintenance.py`, `e2e-optional-profiles.yml` (host `apt --apply` fake-only) |
| Linux CPU thermal limiter + systemd unit template | **Complete (opt-in)** | `scripts/cpu_thermal_limit.py`, `compose/thermal-linux-example.yml`, `host/systemd/cpu-thermal-limit.service.example` | `test_maintenance.py` (fake sysfs/cpufreq only) |
| Lightweight EBML integrity guard & hooks | **Complete (opt-in)** | `scripts/media_integrity_guard.py`, `scripts/sab_integrity_hook.py`, `scripts/arr_post_import_hook.sh`, `compose/integrity-hooks.yml` | `test_media_integrity_guard.py`, `test_integrity_hooks.py`, `test_compose_and_env.py` (synthetic MKVs & fake APIs; live host/SAB/ARR hooks not run in CI) |
| Jellyfin branding/CSS/dashboard configurator | **Complete (opt-in)** | `scripts/jellyfin_config.py`, `templates/jellyfin/` | `test_jellyfin_config_and_collections.py`, `live_e2e_harness.py` (live apply/rollback) |
| Private themes, binary patches, `ScheduledTasks/*.js` | **Excluded** | Omitted intentionally | Unlicensed / version-coupled private assets |
| Recyclarr TRaSH reference generator & starter skeletons | **Complete (opt-in)** | `scripts/recyclarr_presets.py`, `templates/recyclarr/` | `test_recyclarr_presets.py`, `e2e-optional-profiles.yml` + live `recyclarr:9.1.0` sync (`28` Quality Sizes pending after 1st DE-1080p sync → `0/0/0` after 2nd; DE-4K `0/0/0` immediately) |
| Real providers, indexers, credentials, downloads | **Excluded** | Empty placeholders only | Legal/privacy boundary; configure locally |

### Rollback & Recovery Artifacts (`media_sync_state.json`, mode `0600`)

- **`access_snapshots`**: stores up to 20 `previous_policy` objects (including `server_id` and `user_id`) persisted **atomically before** `access_sync` modifies a Jellyfin user. Call `build_access_rollback_plan(snapshot)` for a dry-run rollback preview, then POST `previous_policy` back to `/Users/{user_id}/Policy` (or revert in the Jellyfin Dashboard).
- **`recovery_log`**: stores up to 100 removed-item metadata records (`scope: "metadata_only"`, IDs, title, path, `tmdbId`/`tvdbId`/`imdbId`, quality profile, root folder, timestamp) persisted **atomically before** `deletion_sync` removes an ARR library entry (`deleteFiles=false`). **Important:** `recovery_log` does **NOT** back up, quarantine, or restore deleted media files — use separate storage backups for media files.
- **`collections_snapshots`**: stores up to 20 removed BoxSet metadata records (`scope: "collection_metadata_only"`, `server_id`, `id`, `name`, timestamp) persisted **atomically before** `sync_collections.py` removes a verified `BoxSet` grouping (underlying media files stay untouched).
- **`auto_retention_journal` + `guardian_state` (mode `0600`)**: stores permanent deletion audit entries (`scope: "permanent_arr_delete"`, stage, tier, `initial_import_at`, service, ID, path, status), `emergency_stage`, `sab_paused_by_guardian`, and `failed_cooldowns` (6h anti-loop). **Recoverability vs. Disk Reclamation:** `auto_retention` deletes via `*arr` API (`deleteFiles=true` / `delete_episode_file`), **freeing disk space immediately** (irreversible except from separate media backups — NO extra quarantine wait!). By contrast, `season_quarantine` moves files on the **same device** (fully reversible via `scripts/season_quarantine.py --action restore`, but **does NOT free disk space** until manual hash-gated `--action purge`). `deletion_sync` `recovery_log` removes library entries only (`deleteFiles=false`, metadata/request recovery only).
- **`season_quarantine_journal` + `manifest.json` (mode `0600`)**: stores the reversible quarantine plan (`plan_sha256`, `src`/`dst`, `size_bytes`, `status`, separate `purge_plan_sha256`) persisted **atomically before** any `os.rename`. Restore or resume with `python3 scripts/season_quarantine.py --manifest <PATH> --action restore|resume [--apply]`. Irreversible unlink (`--action purge --apply`) requires **both** `MEDIA_SYNC_SEASON_QUARANTINE_PURGE_ENABLED=true` **and** `--confirm-hash <purge_plan_sha256>` (never calls `shutil.rmtree`).
- **`sab_tuning_backup`**: stores original SABnzbd `misc` values before `sab_tuning_apply` updates them; restore via SABnzbd UI or `mode=set_config&section=misc`.

## Verified vs. Unverified Status

| Area | Layer | Status |
| :--- | :--- | :--- |
| Linux `amd64` & `arm64`, Python `3.12` (stdlib runtime), GNU Bash `5.2`, Docker Compose `v2.40+` | Unit / Validation | **Passed** (`run_tests.sh`, **404/404** tests, **0 skips in CI** on native `ubuntu-24.04` & `ubuntu-24.04-arm`, ShellCheck, CodeQL, base + 13 profiles / 20 services + 5 overlays) |
| `media-sync` container image (`INSTALL_FFMPEG=false`/`true`, `INSTALL_BANNERS=true`) | Hardened Container Smoke | **Passed** (`--read-only`, `cap_drop: ALL`, `no-new-privileges`, `--network none`, native `amd64`/`arm64`) |
| Single-tier stack (`jellyfin`, `sabnzbd`, `prowlarr`, `radarr`, `sonarr`, `media-sync`) | Live Container E2E | **Passed** (bounded Jellyfin readiness polling, loopback-only, `:ro` media, live SQLite backup/restore) |
| Two-tier separate ext4 loopback disk (`jellyfin` + `media-sync`) | Live Container E2E | **Passed** (auto-detected device IDs, `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true`) |
| Optional media apps (`bazarr`, `seerr`, `maintainerr`, `proxy`/`caddy`) | Live Container E2E | **Passed** (`e2e-optional-profiles.yml`; `seerr`/`maintainerr` run as `PUID:PGID`, `maintainerr` `:ro` media, `caddy` `Caddyfile.example` validated + local `:80` proxy header check without external ACME) |
| `recyclarr:9.1.0` (`quality-profiles`) | CLI Smoke & Preview Sync | **Passed** (`--version`/`--help` CLI smoke + `sync --preview` `exit 0` against disposable Radarr; **no live profile apply/TRaSH IDs**) |
| Optional ops (`socket-proxy` GET-only, `beszel`, `dozzle`, `diun`, `autoheal`, `code-server`) | Live Container E2E | **Passed** (`e2e-optional-profiles.yml`; `POST /containers/create -> 405`, `code-server` fail-closed + disposable password; `beszel-agent` requires user hub key/token) |
| `bootstrap_stack.py`, `media-sync` reads, Jellyfin 12 `access_sync` + `/Branding/Configuration` + `user_watch_items` + live `BoxSet` removal preserving synthetic Movie & `.mp4`, SABnzbd 5.2.0 `speedlimit` + `misc` apply/restore + `pause`/`resume` + `is_throttled` + `queue_control` dry-run, Radarr `qualityprofile` + `manualimport` + `unfound_movies` reads, auto-retention fail-closed dry-run check | Live Local API E2E | **Passed** (`e2e-live-api.yml`, `tests/live_e2e_harness.py`; disposable keys, 0 indexers, Jellyfin 12 auth, zero secret echo) |
| Reversible season quarantine/restore on real same-device filesystem + live Jellyfin users/sessions/refresh | Hybrid E2E | **Passed** (`e2e-live-api.yml`; Sonarr episode/file endpoints stubbed because no external TVDB/provider configured) |
| `media-sync` active mutations (14 task loops incl. `orphan_import`, `auto_retention` time-progression, live Discord progress cards, drift/expiry/cap/partial-failure paths, 429/404/5xx/401 & mount fail-closed) | HTTP Contract / Unit Integration | **Passed against local in-process HTTP servers / fakes** (`test_media_sync_api_integration.py`, `test_live_cards.py`, `test_access_sync.py`, `test_parity_tasks.py`, `test_jellyfin_config_and_collections.py`, `test_season_retention_and_orphan_import.py`, `test_season_quarantine.py`, `test_auto_retention.py` — **not** live mutations against real upstream services) |
| Live Discord webhook API delivery, `remote-cloudflare`, `remote-tailscale`, `beszel-agent` hub pairing, Caddy ACME TLS | External Account | **Not tested** (require external webhook/tunnel/tailnet/hub/domain credentials; BP88 tested local Discord transport mock only) |
| macOS / Windows / Podman | Platform | **Not tested** (Linux `amd64` & `arm64` natively verified in CI) |
| `gpu-intel`, `gpu-vaapi-generic`, `gpu-nvidia` | Hardware | **Syntax checked only** (no physical GPU on standard CI runners) |
| `cpu_thermal_limit.py` / `host/modprobe/*` / `host_maintenance.py --apply` | Host / Hardware | **Unit/fake-sysfs/fake-apt only** (not applied to live host OS/sensors) |
| Real Usenet providers, indexers, copyrighted/live downloads, live `*arr` media-file deletions | External / Destructive | **Intentionally excluded** (synthetic fixtures and disposable test objects only) |
