# Full Feature Reference & Capability Matrix

English | [Deutsch](FEATURES.de.md) | [← Back to README](README.md)

This reference holds the complete capability matrix, storage retention modes, common operational commands, and honest CI/testing limits for **Self-Hosted Media Server Blueprint**. For the quick product overview and setup paths, see [README.md](README.md).

> [!IMPORTANT]
> **Public Beta (`v0.4.0-beta.1` — Pre-release):** Start in an isolated test environment with synthetic media, keep dry-run defaults enabled, and never commit real secrets or filled `.env` files. All integrations are designed exclusively for own or lawfully obtained/authorized media. See [CHANGELOG.md](CHANGELOG.md) for upgrade instructions and release notes.

## Three Distinct Storage Modes (All Default OFF / Dry-Run)

| Mode | Module / Script | Behavior | Disk Space | CI Test Coverage |
| :--- | :--- | :--- | :--- | :--- |
| **`auto_retention`** | `scripts/toolkit/sync_auto_retention.py` | Requires `MEDIA_SYNC_ENABLE_AUTO_RETENTION` + `CONFIRM_IRREVERSIBLE` + `RETENTION_DELETE_ENABLED` + `DRY_RUN=false` + `--apply`; 80/90/95% hysteresis, 60-day initial-import (no upgrade reset, no fallback), binge/favorite/tag/stream/Maintainerr/JIT checks, max 1/cycle, Stage-3 SAB pause/resume | **Immediately reclaimed** via `*arr` API (no extra quarantine wait) | HTTP-contract/fake-tested for irreversible deletion; live local API E2E checks its fail-closed dry-run guard |
| **`season_quarantine`** | `scripts/toolkit/sync_season_quarantine.py`, `scripts/season_quarantine.py` | Moves verified same-device files (`os.rename`) after `plan_sha256`, expiry, `0600` manifest + journal persist, and live re-check; supports `--action restore\|resume` and separate hash-gated `--action purge` | **Stays used** until manual hash-gated purge | Unit tests + hybrid real-fs quarantine/restore with live Jellyfin users/sessions/refresh |
| **`deletion_sync`** | `scripts/toolkit/sync_tasks.py` | `deleteFiles=false`; removes metadata/requests and records a metadata/request-only `recovery_log` | **Files untouched** | HTTP-contract tests only |

## Capability Matrix

| Capability | Status | Compose Profile / Script | Safe Default |
| :--- | :--- | :--- | :--- |
| Core media streaming (Jellyfin) | Implemented | default (`docker-compose.yml`) | Loopback `127.0.0.1:8096`, media `:ro,rslave`, mount guard ON |
| Library & subtitle management (Radarr, Sonarr, Bazarr) | Opt-in profile | `--profile media-management` | Disabled; empty config dirs; loopback only; mount guard ON |
| Authorized Usenet download & indexer hub (SABnzbd, Prowlarr) | Opt-in profile | `--profile usenet` | Disabled; zero preconfigured providers/indexers; loopback only |
| Request frontend (Seerr, unpatched upstream) | Opt-in profile | `--profile requests` | Disabled; empty config; loopback only; no third-party patches |
| Retention rules engine (Maintainerr) | Opt-in profile | `--profile retention` | Disabled; media `:ro,rslave`; loopback only; user defines rules |
| Quality profile sync (Recyclarr v9) & TRaSH reference generator | Opt-in profile + stdlib CLI | `--profile quality-profiles` / `scripts/recyclarr_presets.py` / `templates/recyclarr/` | Disabled; references official `trash_id`s only (zero bundled YAML dumps, zero keys/indexers/providers); optional `--profile-variant alternative`, `--audio-tier compatible\|hq`, `--codec-pref allow-x265`, `--exclude-dv-no-hdr` (defaults byte-identical, honest fallbacks); `upgrade.allowed: false`, `delete_old_custom_formats: false`, `reset_unmatched_scores.enabled: false`; dry-run default; hash-bound `--apply` + `0600` pre-overwrite backup; Recyclarr `9.x` version gate |
| Reverse proxy (Caddy `2.11.9-alpine`) | Opt-in profile | `--profile proxy` / `templates/caddy/Caddyfile.example` | Disabled; binds strictly to `127.0.0.1:8088/8448`; own domain/TLS only |
| Local API wiring helper (`bootstrap_stack.py` v2) & optional first-run presets | Implemented (stdlib) | `scripts/bootstrap_stack.py`, `scripts/toolkit/bootstrap_presets.py` | Dry-run default; `--apply --yes`; optional `O_NOFOLLOW` `--discover-keys` (DTD-rejected XML, manual `.env` wins); opt-in `--preset conservative` (`--preset-lang en\|de`, `0600` non-secret pre-write backup, untouched defaults only, Radarr `7.x`/Sonarr `4.x`/SABnzbd `5.x` major-version guard, additive `host_whitelist`); Prowlarr→`*arr` (**0 indexers / 0 Usenet servers**); no redirects/SSRF; recovery gate; Jellyfin/Seerr/Bazarr guided manual only |
| Modular automation daemon (`media-sync`) | Implemented (stdlib) | `--profile automation` / `scripts/media_sync.py` | **Dry-run & proposal-only**; all active tasks default `false` |
| 14 opt-in automation task loops | Implemented (stdlib) | `scripts/toolkit/sync_tasks.py`, `scripts/toolkit/sync_collections.py` | `MEDIA_SYNC_ENABLE_*=false`; mutations require triple opt-in + fail-closed guards; deletion/access/collection sync enforce concrete `plan_sha256` + cap + atomic pre-write snapshots |
| Optional Jellyfin branding/CSS & client configurator | Implemented (opt-in) | `scripts/jellyfin_config.py`, `templates/jellyfin/` | Dry-run default; CSS safety check (no `javascript:` or external `@import`); `plan_sha256` + `0600` pre-write backup + `--rollback-preview` |
| Automatic 3-stage permanent retention (NO extra quarantine wait) | Implemented (opt-in) | `scripts/toolkit/sync_auto_retention.py` | Default OFF; see storage modes table above |
| Season-level retention (proposal-only + optional reversible quarantine) | Implemented (opt-in) | `scripts/toolkit/sync_retention.py`, `scripts/toolkit/sync_season_quarantine.py`, `scripts/season_quarantine.py` | Both default `false`; see storage modes table above |
| Live-updated Discord progress cards & cinema banners | Implemented (opt-in) | `scripts/toolkit/sync_live_cards.py`, `scripts/toolkit/sync_pipeline_cards.py`, `scripts/toolkit/sync_banners.py` | `MEDIA_SYNC_LIVE_CARDS_ENABLED=false`; `MEDIA_SYNC_LIVE_CARDS_MODE=simple\|pipeline` (default `simple`; `pipeline` groups series+season & movie cards with season-pack dedup, episode row bundling, confirmed/TBA air dates, Jellyfin `require_codec` verification, failover note, movie inactive `downloadFailed` priority, fallback refresh gated on `mount_ok`, orphan cleanup, optional `MEDIA_SYNC_LIVE_CARDS_SHOW_REQUESTER=false` real Seerr status, `MEDIA_SYNC_LIVE_CARDS_SHOW_STORAGE=false`, `MEDIA_SYNC_LIVE_CARDS_PUBLIC_URL`); `DISCORD_CARD_STYLE=modern\|classic` (default `modern`, visual-only); optional `MEDIA_SYNC_INSTALL_BANNERS=false` (`pillow==13.0.0`, `960×268` cinema / `960×200` storage-stage / `960×172` status `attachment://hero.png` multipart `POST`/`PATCH` + `keep_hero` + static truthful alt-text, `400`/`413` text fallback); secondary alert cards (`unfound_movies`, `backlog_search` lockout `<t:ts:R>`, `request_healing` lockout, unmatched `orphan_import`, storage exhaustion Stage 1/2/3 & 60s-dedup cleanup); `minimize_data=true` (zero external artwork fetches by default), SSRF/DNS/redirect/5 MiB/12 MP guards |
| Explicit Jellyfin user access sync | Implemented (opt-in) | `scripts/toolkit/sync_access.py` / `templates/media-sync/access-map.example.json` | `MEDIA_SYNC_ENABLE_ACCESS_SYNC=false`; rejects wildcards/duplicates/admin edits/unknown folders; binds `plan_sha256` to server/user/policy + atomic pre-write snapshot |
| Event & progress cards (generic JSON / opt-in Discord) | Implemented | `scripts/toolkit/sync_cards.py` | Secret-sanitized, deduplicated, `DISCORD_CARD_STYLE=modern\|classic` (default `modern`), mock demo mode (`--mock-demo`) |
| Import health, dedup, retry circuit-breaker, consistency audit | Implemented | `scripts/toolkit/sync_media_ops.py` | Read-only classification & proposals; TTL claims |
| 3-stage storage retention safeguards (`80/90/95%`) | Implemented | `scripts/toolkit/sync_retention.py` | **No deletion** unless triple opt-in (`apply` + `MEDIA_SYNC_DRY_RUN=false` + `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true`) + JIT probe; protects tags/favorites/active streams; fail-closed on missing mount/API data |
| Queue monitoring, dynamic throttling, tuning diff | Implemented | `scripts/toolkit/sync_queue.py` | Throttle disabled by default (`SAB_THROTTLE_ENABLED=false`) |
| Local Web Control Panel (plan-only & bootstrap-preview default; opt-in `--enable-apply`) | Implemented (stdlib, no CDN) | `scripts/web_panel.py`, `scripts/web_panel_static/` | Loopback `127.0.0.1:8787` only; zero CORS; token + `HttpOnly`/`SameSite=Strict` + CSRF + Host/Origin checks; mutating routes return `404` unless `--enable-apply` is passed (server-fixed roots, shared locks, nonce/`plan_sha256`, `run_host_setup=False`, separate Start, in-memory bootstrap key discovery, `.env` untouched, 0 indexers; zero stop/down/prune/update/Docker-socket routes) |
| Guided interactive Linux installer, `--doctor` & recovery journal | Implemented (stdlib) | `scripts/install.py`, `scripts/toolkit/installer_core.py`, `scripts/toolkit/installer_doctor.py`, `scripts/toolkit/installer_schema.json`, `scripts/toolkit/installer_i18n.py` | Dry-run default; DE/EN CLI (`--lang en\|de`, EN default, canonical JSON); read-only `--doctor` (no port-conflict false positives); `0600` sibling recovery journal + exclusive `flock` + explicit `--resume`; optional `--start-stack` (default NO); zero secrets stored/logged |
| Guided setup wizard (legacy-compatible helper) | Implemented | `scripts/setup_wizard.py` | Dry-run default; never prompts for or logs secrets |
| GPU transcoding overlays (Intel / generic VA-API / NVIDIA) | Overlays | `compose/gpu-*.yml` | Not enabled by default; syntax checked only |
| Optional CPU thermal limiter (Linux `cpufreq`/`hwmon`) | Implemented (opt-in) | `compose/thermal-linux-example.yml`, `host/systemd/cpu-thermal-limit.service.example` | Dry-run default (`THERMAL_APPLY=false`) |
| Optional EBML media integrity guard & hooks | Implemented (opt-in, stdlib) | `compose/integrity-hooks.yml`, `scripts/media_integrity_guard.py`, `scripts/sab_integrity_hook.py`, `scripts/arr_post_import_hook.sh` | Default OFF (not mounted in base Compose); non-destructive; `unclear` exits `0`; `.media_integrity_blocked` honored by `media-sync` |
| Monitoring & logs (socket-proxy, Beszel, Dozzle) | Opt-in profile | `--profile monitoring` | Disabled; `socket-proxy` strictly internal & GET-only (no host port `2375`); `beszel-agent` on `default` + `socket-proxy-net` |
| Update collector (Diun) + read-only update report | Implemented | `--profile updates` / `scripts/container_update_report.py` | Notification only; auto-updates permanently off |
| Opt-in host OS maintenance helper | Implemented | `scripts/host_maintenance.py` | Dry-run default; empty trusted-origin allowlist fails closed; reboot disabled |
| Backup & safe restore (online SQLite + tar-slip/symlink guards) | Implemented | `scripts/backup_configs.sh`, `scripts/restore_from_backup.sh` | `.env` excluded & pruning off by default; generic optional `rclone` |
| Autoheal (`docker.sock` RW) | Opt-in profile | `--profile autoheal` | Disabled; non-root `65534:${DOCKER_GID:-65534}`; label opt-in (`autoheal=true`); see [SECURITY.md](SECURITY.md) |
| Remote access (Cloudflare Tunnel / Tailscale) | Opt-in profiles | `--profile remote-cloudflare` / `remote-tailscale` | Disabled; empty tokens / no default tailnet values |
| Browser IDE (`code-server`) | Opt-in profile | `--profile tools` | Disabled; loopback only; fails closed without password |
| Third-party UI themes / binary patches | **Excluded** | Link to upstream docs | Avoids unlicensed assets & fragile version-coupled patches |
| Preconfigured indexers, providers, or quality YAMLs | **Excluded** | Link to upstream docs | Users supply only their own authorized sources and profiles |
| Automatic media deletion / auto-update / auto-reboot | **Excluded by default** | Explicit opt-in gates only | Fail-closed safety posture |

## Secure Defaults

- **Loopback-only ports:** Every published port binds to `${BIND_ADDRESS:-127.0.0.1}`.
- **Empty secrets:** All keys, passwords, tokens, and provider URLs in [`.env.example`](.env.example) are empty.
- **Fail-closed mount guards:** Media containers refuse to start if the mount canary is missing or (when enabled) on the root device.
- **No secret echoing:** HTTP clients, event cards, notifications, and error messages mask query secrets, bearer tokens, and webhook tokens.
- **Pure Python stdlib:** All helper scripts, `install.py`, `web_panel.py`, `media_sync.py`, and `setup_wizard.py` require zero third-party pip packages.

## Common Commands

```bash
# Guided Linux installer, read-only doctor & diagnostics (dry-run default; --lang de for German)
python3 scripts/install.py
python3 scripts/install.py --lang de
python3 scripts/install.py --doctor
python3 scripts/install.py --doctor --json
python3 scripts/install.py --list-options
python3 scripts/install.py --plan --json

# Optional local Web Control Panel (127.0.0.1:8787 only; read-only default)
python3 scripts/web_panel.py
# Explicit opt-in for locally authorized apply & separate stack start
python3 scripts/web_panel.py --enable-apply

# Local API wiring preview v2 (dry-run default, 0 indexers; optional --discover-keys)
python3 scripts/bootstrap_stack.py --loopback --dry-run
python3 scripts/bootstrap_stack.py --discover-keys --config-dir ./runtime/config --profiles media-management,usenet --loopback --dry-run

# Mock event & progress cards (zero network/filesystem changes)
python3 scripts/media_sync.py --mock-demo

# Validate media-sync environment config & run one read-only cycle
python3 scripts/media_sync.py --config-check
python3 scripts/media_sync.py --once --dry-run

# Isolated unit, integration, and Compose validation tests
./scripts/run_tests.sh
docker compose config >/dev/null

# Read-only health check, own-media audit & single-file EBML check
python3 scripts/healthcheck.py --data-dir ./runtime/data --media-dir ./runtime/media --jellyfin-url http://127.0.0.1:8096
python3 scripts/media_audit.py /path/to/your-media --type movie --probe
python3 scripts/media_integrity_guard.py check-file /path/to/video.mkv --json

# SQLite-consistent backup & safe restore previews
./scripts/backup_configs.sh --dry-run
./scripts/restore_from_backup.sh --dry-run /path/to/backup.tar.gz

# Read-only container update report, controlled digest-pinned CLI updater & maintenance dry-run
python3 scripts/container_update_report.py --dry-run
python3 scripts/update_stack.py --services radarr --target radarr=lscr.io/linuxserver/radarr:<TAG>@sha256:<DIGEST> --lang en
./scripts/docker_maintenance.sh --dry-run
```

## Verified CI Status & Honest Limitations

- **Verified in CI / Linux test environment:** Native **`linux/amd64` (`ubuntu-24.04`) & `linux/arm64` (`ubuntu-24.04-arm`)** matrices (verified via `scripts/verify_ci_arch.sh`, zero QEMU emulation; all 21 pinned images checked for dual-arch manifests), Python `3.12` (stdlib-only runtime; pinned `playwright==1.66.1` strictly for optional `tests/visual_browser_e2e.py` screenshot CI artifacts), GNU Bash `5.2`, Docker Compose `v2.40+`; **248/248** isolated unit/integration tests (including `TestHealingAndImportParity` for service-scoped queue tracking, SAB unpack/repair protection & `failed` grace, fail-closed `mount_ok`/`sab_queue` orphan queue cleanup without blocklisting, targeted replacement `EpisodeSearch`/`MoviesSearch`, hierarchical `ImportClaimTracker`, `is_blocked_queue_record`, `force_import` settle/`in_flight`/timeout/already-imported cleanup/`validate_video_file`, `orphan_import` `latest_mtime`/aliases/`active_paths`/Sonarr `episodes()` verification/cooldown, Sonarr episode-level backlog search w/ fresh-release silent probes, SAB/disk dedup, `hasFile` lockout suppression, bundled alerts & fast-fail, sequel-safe `sab_queue_control` `switch` ordering & `del_files=False` purge, `usenet_cleanup` category-root protection, tiered ages, JIT `guard.verify_integrity()`, and optional zombie SAB slot grace, `request_healing` ancient skip/recovery/prune, plus end-to-end `MediaSyncRuntime.run_cycle()` verification, `TestPipelineRegressionFixes` for fanart `backdrop_url` fetching, `keep_hero` decision before artwork fetches, static status-banner `<t:…:R>` UTC date rendering, season-pack overlap deduplication keeping independent/no-ep jobs, and real-schema `tvdbId`-only requester & `queue.kbpersec` verification, `TestStorageBannerAndSecondaryAlerts` for generic `960×200` Stage 1/2/3 storage banners with dynamic thresholds, `unfound_movies` real profile labels, `backlog_search` `<t:ts:R>` lockout alerts, `request_healing` opt-in requester lockout alerts, unmatched `orphan_import` alerts, and `auto_retention` Stage 1/2/3 exhaustion cooldown/escalation alerts, `TestPipelineCardRenderingAndBehavior`, `TestStaticAltTextAndLiveLifecycle`, and `TestPipelineConfigAndClients` for `MEDIA_SYNC_LIVE_CARDS_MODE=pipeline`, series+season/multi-season grouping, season-pack `downloadId` dedup, episode bundling/overflow, confirmed vs. TBA air dates, opt-in Seerr requester & real approval status, `show_storage` + `mount_ok`, `require_codec` Jellyfin verification, partial API outage fail-closed, movie inactive `downloadFailed` priority, fallback refresh cap, orphan cleanup, restart persistence, static truthful attachment alt-text across lifecycle, `classic` text-only, and `minimize_data` redaction, `TestCinemaBanners` composite `960×268`/`960×172` PNG rendering, `attachment://hero.png` multipart `POST`/`PATCH`/`keep_hero`/`400` fallback, `classic` unchanged, decompression-bomb/SSRF/size/redirect guards, and hardened `INSTALL_BANNERS=true` container smoke on native `amd64`/`arm64`, `TestLiveCards` `DISCORD_CARD_STYLE=modern|classic` dual-style Discord live/status/panorama embeds, slim `▰`/`▱` & block `█`/`░` bars, zero KV/stage/% duplication, DE decimal comma & `"Import läuft"`, balanced panorama summary strip, `WebhookNotifier.send(lang, card_style)` forwarding, word-boundary title truncation, terminal-state classification for API outage, SAB history `Failed`, `*arr` import failures/pending/importing, DE/EN labels, and `delete_on_complete` safety, `RecyclarrPresetsTests` with optional alternative UHD/audio/codec/DV tuning + live `recyclarr:9.1.0` `sync` + API readback + idempotent repeat against pinned Radarr `7.x` & Sonarr `4.x`, `BootstrapPresetTests`, live Web Panel `conservative`/`de` preset E2E on pinned Radarr `7.x`/Sonarr `4.x`/SABnzbd `5.x`, `ScanGuardTests` with portable distinct-inode verification + live Jellyfin 12 `RefreshLibrary` trigger pause/restore round-trip, `backup_restore` portable same-device guard, `bootstrap_stack.py` CLI custom-port/priority/validation tests, `doctor` `.env`-scoped port + fixed-name collision detection, `UpdateStackUnitTests` and real isolated container `update-stack-e2e`, `WebPanelBootstrapIntegrationTests`, `WebPanelAuthorizedApplyTests`, `setup_host.sh --create-canary` tests, strict doctor HTTP probe semantic tests, rootless Docker subuid/`EACCES`/HTTP-400 sanitization tests, numeric env-diff equality tests, `bootstrap_stack.py` v2 key-discovery/proxy-bypass/redirect/SSRF/recovery-gate/Prowlarr tests, read-only `--doctor` & `SIGKILL` crash-recovery/lock/resume tests, local Web Control Panel security/parity/DE-localization/export tests, DE/EN installer i18n parity, optional `--start-stack` guards, opt-in EBML integrity guard & SABnzbd/ARR hook tests, opt-in automatic 3-stage retention time-progression tests, reversible season quarantine/restore/resume/separate-purge tests, daemon shutdown restore, SABnzbd 5.x `set_config` response-shape regression tests, Jellyfin 12 boot polling, and in-process HTTP contract tests for 14 opt-in `media-sync` task loops — **not** live upstream mutations for contract-only tasks); ShellCheck (`--severity=error`); Compose validation across base + **13 profiles / 20 services + 5 overlays**; **`web-panel-apply-e2e`**; hardened `media-sync` container builds; clean-host **Single-Tier & Two-Tier E2E**; **optional profiles E2E** (`bazarr`, `seerr`, `maintainerr` `:ro`, local `caddy` proxy without ACME, `socket-proxy` internal-only zero host ports & GET-only `405`, `beszel` + `beszel-agent` real container metrics via `socket-proxy-net`, `dozzle`, `diun`, non-root `autoheal` selective restart of labeled unhealthy container only, `code-server`, and `recyclarr:9.1.0` CLI smoke); and **live local API E2E**, plus **visual browser E2E (`e2e-visual-browser.yml`)** with 14-day synthetic PNG screenshot artifacts across `EN`/`DE`, `1280×800` & `390×844`, and `amd64`/`arm64`.
- **Web Control Panel, rootful vs. rootless & fixed-name limits:** `scripts/web_panel.py` stays strictly read-only / plan-only / bootstrap-preview-only by default (`404` on mutating endpoints). Passing `--enable-apply` enables locally authorized `.env`/state apply, separate readiness-gated stack start, and opt-in `bootstrap_stack.py` v2 API-link apply (in-memory key discovery only, `.env` untouched, 0 indexers, Seerr/Bazarr manual; zero stop/down/prune/update/host-setup/raw Docker-socket routes). **Standard rootful Docker is the recommended operating mode** (verified full-stack on ARM64 rootful VM: MediaSync, Seerr/Maintainerr first run, Radarr/Sonarr root folders, synthetic byte-identical Radarr import, Jellyfin browser playback, SAB wizard with local NNTP mock, Dozzle/Diun GET-only proxy, 10/10 SQLite backup integrity + isolated restore). **Rootless Docker (`PUID > 0`) is not claimed as fully supported** — reproducible `EACCES`/subuid bind-mount limits affect `media-sync`, `seerr`, `maintainerr`, `beszel`, `*arr` root folders, and live backup archiving (`docker unshare` does not exist in Docker CLI; see [FIRST_RUN.md](FIRST_RUN.md#9-rootless-docker-notes--upstream-log-hygiene)). Fixed container and network names (`media-net`, `socket-proxy-net`) prevent running two stacks on the same Docker daemon even with different `COMPOSE_PROJECT_NAME` (fail-closed collision check added). Observed ARM64 idle measurement under `compact`: Bazarr `~187.6–241 / 256 MiB` (measurement recorded; limits unchanged).
- **Not runtime-verified / excluded / scan-guard limits:** Scan Guard (`scripts/toolkit/scan_guard.py`) cannot pause Jellyfin's real-time `LibraryMonitor` (`inotify`), manual UI-triggered scans, or `*arr` internal scheduled disk rescans; controlled updates (`scripts/update_stack.py`) are CLI-only. Also not CI-verified or excluded: `beszel-agent` (requires hub key/token), `remote-cloudflare`, `remote-tailscale`, Caddy external ACME/Let's Encrypt TLS, live Discord webhook delivery, live upstream mutations for `*arr` import/delete, Seerr, Maintainerr, `sab_queue_control` purges, and full live Sonarr episode-file quarantine (contract/hybrid tested only), macOS/Windows/Podman, hardware GPU transcoding overlays, `cpu_thermal_limit.py` on physical sensors/cpufreq, `host_maintenance.py --apply` with real `apt`, real Usenet providers/indexers, real downloads, real `*arr` media deletions, custom branded themes/banners, binary patches, private `ScheduledTasks/*.js`, Seerr role-specific permission sync, blind `usenet_cleanup.emergency()` wipe, and proprietary client homescreen YAML.
- `scripts/backup_configs.sh` uses GNU `tar` options (`--transform`, `--warning=no-file-changed`).
- `templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example` modifies a binary inside `linuxserver/jellyfin` and must be re-tested after every Jellyfin image update.
- Always consult official upstream documentation before configuring Usenet providers, indexers, quality profiles, or request workflows.
