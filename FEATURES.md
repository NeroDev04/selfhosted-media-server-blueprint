# Full Feature Reference & Capability Matrix

English | [Deutsch](FEATURES.de.md) | [← Back to README](README.md)

This reference holds the complete capability matrix, storage retention modes, common operational commands, and honest CI/testing limits for **Self-Hosted Media Server Blueprint**. For the quick product overview and setup paths, see [README.md](README.md).

> [!IMPORTANT]
> **Public Beta (`v0.4.0-beta.2` — Pre-release):** Start in an isolated test environment with synthetic media, keep dry-run defaults enabled, and never commit real secrets or filled `.env` files. All integrations are designed exclusively for own or lawfully obtained/authorized media. See [CHANGELOG.md](CHANGELOG.md) for upgrade instructions and release notes.

## Three Distinct Storage Modes (All Default OFF / Dry-Run)

| Mode | Module / Script | Behavior | Disk Space | CI Test Coverage |
| :--- | :--- | :--- | :--- | :--- |
| **`auto_retention`** | `scripts/toolkit/sync_auto_retention.py` | Requires `MEDIA_SYNC_ENABLE_AUTO_RETENTION` + `CONFIRM_IRREVERSIBLE` + `RETENTION_DELETE_ENABLED` + `DRY_RUN=false` + `--apply`; 80/90/95% hysteresis, 60-day initial-import (no upgrade reset, no fallback), binge/favorite/tag/stream/Maintainerr (collection & rule exclusions, queued tie-break, post-delete removal)/JIT checks, disabled-user exclusion, sequel-safe SAB slot purge (`del_files=False`), max 1/cycle, Stage-3 SAB pause/resume | **Immediately reclaimed** via `*arr` API (no extra quarantine wait) | HTTP-contract/fake-tested for irreversible deletion; live local API E2E checks its fail-closed dry-run guard |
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
| Quality profile sync (Recyclarr v9) & TRaSH reference generator | Opt-in profile + stdlib CLI | `--profile quality-profiles` / `scripts/recyclarr_presets.py` / `templates/recyclarr/` | Disabled; references official `trash_id`s only (zero bundled YAML dumps, zero keys/indexers/providers); optional `--profile-variant alternative`, `--audio-tier compatible\|hq`, `--codec-pref allow-x265`, `--exclude-dv-no-hdr`, `--naming jellyfin-id` (`jellyfin-imdb`/`jellyfin-tvdb`, defaults byte-identical, honest fallbacks); `upgrade.allowed: false`, `delete_old_custom_formats: false`, `reset_unmatched_scores.enabled: false`; dry-run default; hash-bound `--apply` + `0600` pre-overwrite backup; Recyclarr `9.x` version gate; default `RECYCLARR_MEM_LIMIT=384m` (`--doctor` advisory `<384m`, no auto-migration) |
| Reverse proxy (Caddy `2.11.9-alpine`) | Opt-in profile | `--profile proxy` / `templates/caddy/Caddyfile.example` | Disabled; binds strictly to `127.0.0.1:8088/8448`; own domain/TLS only |
| Local API wiring helper (`bootstrap_stack.py` v2) & optional first-run presets | Implemented (stdlib) | `scripts/bootstrap_stack.py`, `scripts/toolkit/bootstrap_presets.py` | Dry-run default; `--apply --yes`; optional `O_NOFOLLOW` `--discover-keys` (DTD-rejected XML, manual `.env` wins); opt-in `--preset conservative` (`--preset-lang en\|de`) plus separate opt-ins `--jellyfin-id-naming`, `--delay-minutes <15..1440>` (preserves torrent settings), `--sab-allow-internal-host` (additive exact hostname in `host_whitelist`, never `*`; `preset=none` pre-checks and blocks missing host instead of blind HTTP 400), `--sab-low-impact` (verified `sabnzbd:5.2.0` allowlist; pauses dupes via `no_dupes`/`no_smart_dupes=2`, skips deprecated `no_series_dupes` & host-sized params), `--bazarr-link` (Bazarr `1.x` Radarr/Sonarr links only, 0 providers, `auth.apikey` `O_NOFOLLOW` discovery, `0600` non-secret backup, readback-verified), `--arr-auto-unmonitor`, `--arr-delete-empty-folders` (all default off, readback-verified, `0600` pre-write backup, untouched defaults only, Radarr `7.x`/Sonarr `4.x`/SABnzbd `5.x`/Bazarr `1.x` major-version guard); Prowlarr→`*arr` (**0 indexers / 0 Usenet servers**); no redirects/SSRF; recovery gate; Jellyfin/Seerr/Maintainerr guided checklists in [SERVICE_SETUP.md](SERVICE_SETUP.md) |
| Modular automation daemon (`media-sync`) | Implemented (stdlib) | `--profile automation` / `scripts/media_sync.py` | **Dry-run & proposal-only**; `MEDIA_SYNC_DRY_RUN=false` alone keeps dry-run active until `--apply` is also passed via Compose override; all active tasks default `false` |
| 14 opt-in automation task loops | Implemented (stdlib) | `scripts/toolkit/sync_tasks.py`, `scripts/toolkit/sync_collections.py` | `MEDIA_SYNC_ENABLE_*=false`; mutations require triple opt-in + fail-closed guards; deletion/access/collection sync enforce concrete `plan_sha256` + cap + atomic pre-write snapshots |
| Optional Jellyfin branding/CSS & client configurator | Implemented (opt-in) | `scripts/jellyfin_config.py`, `templates/jellyfin/` | Dry-run default; CSS safety check (no `javascript:` or external `@import`); `plan_sha256` + `0600` pre-write backup + `--rollback-preview` |
| Automatic 3-stage permanent retention (NO extra quarantine wait) | Implemented (opt-in) | `scripts/toolkit/sync_auto_retention.py` | Default OFF; see storage modes table above |
| Season-level retention (proposal-only + optional reversible quarantine) | Implemented (opt-in) | `scripts/toolkit/sync_retention.py`, `scripts/toolkit/sync_season_quarantine.py`, `scripts/season_quarantine.py` | Both default `false`; see storage modes table above |
| Live-updated Discord progress cards & cinema banners | Implemented (opt-in) | `scripts/toolkit/sync_live_cards.py`, `scripts/toolkit/sync_pipeline_cards.py`, `scripts/toolkit/sync_banners.py` | `MEDIA_SYNC_LIVE_CARDS_ENABLED=false`; `MEDIA_SYNC_LIVE_CARDS_MODE=simple\|pipeline` (default `simple`; `pipeline` groups series+season & movie cards with season-pack dedup, episode row bundling, confirmed/TBA air dates, Jellyfin `require_codec` verification, failover note, movie inactive `downloadFailed` priority, fallback refresh gated on `mount_ok`, orphan cleanup, optional `MEDIA_SYNC_LIVE_CARDS_SHOW_REQUESTER=false` real Seerr status, `MEDIA_SYNC_LIVE_CARDS_SHOW_STORAGE=false`, `MEDIA_SYNC_LIVE_CARDS_PUBLIC_URL`); `DISCORD_CARD_STYLE=modern\|classic` (default `modern`, visual-only); optional `MEDIA_SYNC_INSTALL_BANNERS=false` (`pillow==13.0.0`, `960×268` cinema / `960×200` storage-stage / `960×172` status `attachment://hero.png` multipart `POST`/`PATCH` + `keep_hero` + static truthful alt-text, `400`/`413` text fallback); secondary alert cards (`unfound_movies`, `backlog_search` lockout `<t:ts:R>`, `request_healing` lockout, unmatched `orphan_import`, storage exhaustion Stage 1/2/3 & 60s-dedup cleanup); `minimize_data=true` (zero external artwork fetches by default), SSRF/DNS/redirect/5 MiB/12 MP guards |
| Explicit Jellyfin user access sync | Implemented (opt-in) | `scripts/toolkit/sync_access.py` / `templates/media-sync/access-map.example.json` | `MEDIA_SYNC_ENABLE_ACCESS_SYNC=false`; rejects wildcards/duplicates/admin edits/unknown folders; binds `plan_sha256` to server/user/policy + atomic pre-write snapshot |
| Event & progress cards (generic JSON / opt-in Discord) | Implemented | `scripts/toolkit/sync_cards.py` | Secret-sanitized, deduplicated, `DISCORD_CARD_STYLE=modern\|classic` (default `modern`), mock demo mode (`--mock-demo`) |
| Import health, dedup, retry circuit-breaker, consistency audit | Implemented | `scripts/toolkit/sync_media_ops.py` | Read-only classification & proposals; TTL claims |
| 3-stage storage retention safeguards (`80/90/95%`) | Implemented (proposal-only) | `scripts/toolkit/sync_retention.py` | **Strictly proposal-only in ALL settings** (`dry_run=True`, `applied_deletions=[]`, never pauses/resumes SABnzbd); all mutating deletions and Stage-3 SAB pause/resume execute exclusively via `sync_auto_retention.run_auto_retention_task()` behind explicit opt-in flags + journal + JIT probe |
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
| Backup & safe restore (online SQLite + tar-slip/symlink guards) | Implemented | `scripts/backup_configs.sh`, `scripts/restore_from_backup.sh` | `.env` excluded & pruning off by default; preserves `compose/`, `scripts/`, `host/` subdirs and includes `requirements-banners.txt` (PR #81); generic optional `rclone` |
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

- **Verified in CI (native dual-arch, 0 skips):** Native **`linux/amd64` (`ubuntu-24.04`) & `linux/arm64` (`ubuntu-24.04-arm`)** matrices (verified via `scripts/verify_ci_arch.sh`, zero QEMU emulation; all 21 pinned images checked for dual-arch manifests), Python `3.12` (stdlib-only runtime; CI installs pinned `requirements-banners.txt` + `ffmpeg`/`ffprobe` + Noto fonts strictly for full test coverage, and pinned `playwright==1.66.1` strictly for optional `tests/visual_browser_e2e.py` screenshot CI artifacts), GNU Bash `5.2`, Docker Compose `v2.40+`; **404/404** isolated unit/integration tests with **0 skips in CI** (local runs without `ffmpeg`/`ffprobe` skip `test_real_ffprobe_sample_rejection`; covering backup/restore subdir preservation + `requirements-banners.txt` + 5 Phase-1 fail-closed symlink/type-conflict cases, `web_panel.py --authorized-data-root` `CONFIG_DIR` precedence & Block-C flags, Maintainerr `3.34.0` exclusion/collection contract, retention/safety/auto-retention/season-quarantine/deletion-sync guards, healing/import/orphan/backlog/usenet-cleanup parity, pipeline/live-card/cinema-banner rendering with SSRF & decompression-bomb guards, Recyclarr `9.1.0` preset generator + live sync/repeat, `bootstrap_stack.py` v2 + `bootstrap_presets.py` incl. `--bazarr-link` & `--sab-allow-internal-host`, `ScanGuard` + Jellyfin 12 `RefreshLibrary` pause/restore, read-only `--doctor` & crash recovery, `UpdateStack` unit + isolated container E2E, DE/EN installer parity, EBML integrity guard/hooks, and in-process HTTP contract tests for 14 opt-in `media-sync` task loops — **not** live upstream mutations for contract-only tasks); ShellCheck (`--severity=error`); CodeQL (`actions`, `javascript-typescript`, `python`); Compose validation across base + **13 profiles / 20 services + 5 overlays**; **`web-panel-apply-e2e`**; hardened `media-sync` container builds (default stdlib, `INSTALL_FFMPEG=true`, `INSTALL_BANNERS=true`); clean-host **Single-Tier, Two-Tier & official CLI Installer E2E** (`e2e-installer`: `install.py --plan`, refusal gates, plain `--apply --yes`, explicit `--start-stack`, `--doctor`, idempotent secret preservation, `--resume`, modular `media-management,usenet,automation` + `integrity-hooks`); **optional profiles E2E** (`bazarr`, `seerr`, `maintainerr` `:ro`, local `caddy` proxy without ACME, `socket-proxy` internal-only zero host ports & GET-only `405`, `beszel` + `beszel-agent` real container metrics via `socket-proxy-net`, `dozzle`, `diun`, non-root `autoheal` selective restart of labeled unhealthy container only, `code-server`, and `recyclarr:9.1.0` CLI smoke); **live local API E2E**; and **visual browser E2E (`e2e-visual-browser.yml`)** with 14-day synthetic PNG screenshot artifacts across `EN`/`DE`, `1280×800` & `390×844`, and `amd64`/`arm64`.
- **Additional live ARM64 rootful verification (synthetic data, user-reported):**
  - **Restore check (BP87r, `c873cef`):** 979 restored files, 9/9 real service DBs (`quick_check`), paths/hashes/modes, 5 negative fail-closed cases, legacy archive restore without `requirements-banners.txt`, fresh `media-sync` build, and Jellyfin login/favorite/resume/HTTP 206 playback passed.
  - **Full-stack check (BP88):** fresh `media-sync` build with Pillow/`ffprobe`, real synthetic `*arr`/SAB imports (identical hash), `first_import_scan` verified in `4 s` (`0600` state, 0 extra scans after restart), `MEDIA_SYNC_DRY_RUN=false` alone intentionally stays dry-run without `--apply`, `10 MiB` playability floor (`media_server_checks.py: MIN_MEDIA_SIZE_BYTES`) explained unplayable fixture, local Discord transport `POST`/`429`/clamp/recovery/`PATCH` without PNG re-upload + Noto umlauts passed (**no new live Discord API test**), Recyclarr `384m` DE-1080p first sync left `28` Quality Sizes pending (upstream `9.1.0`) → second sync → preview `0/0/0` (DE-4K immediately `0/0/0`), `integrity-hooks` and `code-server` live passed.
- **Web Control Panel, rootful vs. rootless & fixed-name limits:** `scripts/web_panel.py` stays strictly read-only / plan-only / bootstrap-preview-only by default (`404` on mutating endpoints). Passing `--enable-apply` enables locally authorized `.env`/state apply, separate readiness-gated stack start, and opt-in `bootstrap_stack.py` v2 API-link apply (in-memory key discovery only, `.env` untouched, 0 indexers, optional `bazarr_link` with 0 providers, Seerr/Maintainerr guided; zero stop/down/prune/update/host-setup/raw Docker-socket routes). **Standard rootful Docker is the recommended operating mode.** **Rootless Docker (`PUID > 0`) is not claimed as fully supported** — reproducible `EACCES`/subuid bind-mount limits affect `media-sync`, `seerr`, `maintainerr`, `beszel`, `*arr` root folders, and live backup archiving (`docker unshare` does not exist in Docker CLI; see [FIRST_RUN.md](FIRST_RUN.md#9-rootless-docker-notes--upstream-log-hygiene)). Fixed container and network names (`media-net`, `socket-proxy-net`) prevent running two stacks on the same Docker daemon even with different `COMPOSE_PROJECT_NAME` (fail-closed collision check added). Observed ARM64 idle measurement under `compact`: Bazarr `~187.6–241 / 256 MiB` (measurement recorded; limits unchanged).
- **Not runtime-verified / excluded / scan-guard / SAB-queue limits:** Scan Guard (`scripts/toolkit/scan_guard.py`) cannot pause Jellyfin's real-time `LibraryMonitor` (`inotify`), manual UI-triggered scans, or `*arr` internal scheduled disk rescans; controlled updates (`scripts/update_stack.py`) are CLI-only. **Consciously safer fail-closed Usenet cleanup parity:** filesystem staging cleanup for stale unreferenced folders and `_FAILED_`/`_UNPACK_` temp files stays active behind opt-in + JIT write probe, while automatic deletion of unlinked SABnzbd queue slots is intentionally disabled because SABnzbd's read-only `mode=queue` API exposes no authoritative per-slot provenance (unlinked slots are retained as deduplicated read-only diagnostics). Still **not** CI-verified or excluded (credential-/hardware-dependent or destructive): live Discord webhook API delivery (local transport mock only), `beszel-agent` hub pairing, `remote-cloudflare`, `remote-tailscale`, Caddy external ACME/Let's Encrypt TLS, live upstream mutations for `*arr` deletions, Seerr, Maintainerr, `sab_queue_control` purges, and full live Sonarr episode-file quarantine (contract/hybrid tested only), macOS/Windows/Podman, hardware GPU transcoding overlays, `cpu_thermal_limit.py` on physical sensors/cpufreq, `host_maintenance.py --apply` with real `apt`, real Usenet providers/indexers, real downloads, custom branded themes/banners, binary patches, private `ScheduledTasks/*.js`, Seerr role-specific permission sync, blind `usenet_cleanup.emergency()` wipe, and proprietary client homescreen YAML.
- **Architecture decisions & consciously excluded upstream/private patterns:** `build_panorama_embed_payload()` is explicitly a read-only library/preview helper (not emitted by the `media_sync` daemon loop). `deletion_sync` Case B (`removed-from-app` cascading cleanup) is excluded by design in favor of Case A with `plan_sha256` + `recovery_log`. Upstream runtime patches (`seerr-patches/`), proprietary client homescreen YAML rewrites, Jellyfin `User.Configuration` sync, and Seerr role-bitmask sync stay excluded from Blueprint core and remain manual/individual choices. `SSD_EMERGENCY_FREE_GB` is deprecated/removed (non-fatal warning in `--config-check` if set); blind emergency SSD wipes are intentionally excluded.
- `scripts/backup_configs.sh` uses GNU `tar` option `--warning=no-file-changed` (config archiving itself uses Python `tarfile`).
- `templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example` modifies a binary inside `linuxserver/jellyfin` and must be re-tested after every Jellyfin image update.
- Always consult official upstream documentation before configuring Usenet providers, indexers, quality profiles, or request workflows.
