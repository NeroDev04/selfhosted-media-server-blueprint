# Self-Hosted Media Server Blueprint

English | [Deutsch](README.de.md)

[![CI](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/ci.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/ci.yml)

> [!WARNING]
> **Public Beta (`v0.3.0-beta.1` — Feature-Parity Milestone):** Automated CI verifies **141 unit/integration tests** (including opt-in EBML integrity guard & SABnzbd/ARR hook tests, opt-in automatic 3-stage retention with simulated day-59/day-60/upgrade-reset/binge/Stage-2/Stage-3/SAB-pause-resume tests, reversible same-device season quarantine/restore/resume/separate-purge tests, daemon shutdown restore, SABnzbd 5.x `set_config` response-shape regression tests, Jellyfin 12 boot-polling tests, and in-process HTTP contract tests for 14 opt-in `media-sync` task loops, live Discord progress cards, explicit access sync, `jellyfin_config.py`, `sync_collections.py`, and guarded deletion/Seerr sync), **Docker Compose validation** (base stack, 13 optional profiles / 20 services, 5 overlays), **ShellCheck**, hardened **`media-sync` container builds**, **clean-host Single-Tier + Two-Tier E2E**, **optional profiles E2E** (`bazarr`, `seerr`, `maintainerr`, `caddy` local proxy, `socket-proxy` GET-only, `beszel`, `dozzle`, `diun`, `autoheal`, `code-server`, plus `recyclarr` CLI smoke), and **live local API E2E** (`bootstrap_stack.py` dry-run/apply/idempotency with 0 indexers, `media-sync` live reads/auth-isolation/missing-mount/dry-run guard, **Jellyfin 12 `/Startup/Configuration` readiness + `access_sync` apply/idempotency/rollback + `/Branding/Configuration` apply/snapshot/rollback + `user_watch_items` read + live `BoxSet` removal preserving synthetic Movie & `.mp4`**, **SABnzbd 5.2.0 runtime `speedlimit` + `misc` tuning apply/restore + `pause`/`resume` + `is_throttled` + `queue_control` dry-run**, **Radarr `qualityprofile` + `manualimport` + `unfound_movies` reads**, **hybrid real-fs season quarantine/restore with live Jellyfin users/sessions/refresh**, and **Recyclarr v9.1.0 `sync --preview` (`exit 0`, zero deprecation warning)**). **Note the three distinct storage modes (all default OFF/dry-run):** `auto_retention` (`MEDIA_SYNC_ENABLE_AUTO_RETENTION` + `CONFIRM_IRREVERSIBLE` -> immediate irreversible disk reclamation via `*arr` API, no extra quarantine wait; **irreversible deletion path is HTTP-contract/fake-tested only, while live local API E2E checks its fail-closed dry-run guard**), `season_quarantine` (reversible same-device file move; disk space stays used until manual hash-gated purge), and `deletion_sync` (`deleteFiles=false`, metadata/request-only `recovery_log`). **Untested/excluded items are detailed honestly in [ARCHITECTURE.md](ARCHITECTURE.md).** Start in an isolated test environment with synthetic media, keep dry-run defaults enabled, and never commit real secrets or filled `.env` files.

Modular, hardware-independent, secure-by-default Docker Compose and operations blueprint for running a self-hosted media server and optional authorized media-management workflows (including user-configured, lawful Usenet setups).

> [!IMPORTANT]
> This repository contains **zero production credentials, zero preconfigured providers or indexers, zero real media titles, zero copyrighted downloads, and zero private host topology**. All optional integrations start empty and disabled; all examples and test fixtures are synthetic.

## Easy First-Run Path

1. **Run the guided Linux installer (dry-run preview by default; English default or `--lang de` for German; zero secrets asked, zero remote scripts):**
   ```bash
   python3 scripts/install.py
   # German interactive mode:
   python3 scripts/install.py --lang de
   # Preview non-interactively or inspect the versioned schema (for future web UI):
   python3 scripts/install.py --list-options
   python3 scripts/install.py --plan --json
   ```
   The lightweight `python3 scripts/setup_wizard.py` helper remains fully supported, and manual setup stays unchanged (see [QUICKSTART.md](QUICKSTART.md)). After starting your stack and entering local API keys in `.env`, you can preview automated Radarr/Sonarr wiring with `python3 scripts/bootstrap_stack.py --loopback --dry-run` (`--apply` opts in). For service wiring, storage layout, LAN/Caddy proxy setup, Recyclarr starter docs, and upgrade/rollback steps, see [FIRST_RUN.md](FIRST_RUN.md). Prefer optional AI-assisted planning without sharing secrets? See [AI_SETUP.md](AI_SETUP.md).
2. **Validate tests and Compose configuration:**
   ```bash
   ./scripts/run_tests.sh
   docker compose config >/dev/null
   ```
3. **Prepare local directories and mount canary (`MEDIA_DIR` must be mounted if separate-device guard is enabled):**
   ```bash
   ./scripts/setup_host.sh --dry-run
   # Create directories and place .mount_ok on mounted media storage (see QUICKSTART.md)
   ```
4. **Start the minimal core (Jellyfin on `127.0.0.1:8096` only, read-only media mount):**
   ```bash
   docker compose up -d
   ```
5. **Opt in to additional profiles only as needed:**
   ```bash
   # Example: add authorized Usenet, media management, automation (dry-run), and monitoring
   docker compose \
     --profile media-management \
     --profile usenet \
     --profile automation \
     --profile monitoring \
     up -d
   ```

## Capability Matrix

| Capability | Status | Compose Profile / Script | Safe Default |
| :--- | :--- | :--- | :--- |
| Core media streaming (Jellyfin) | Implemented | default (`docker-compose.yml`) | Loopback `127.0.0.1:8096`, media `:ro,rslave`, mount guard ON |
| Library & subtitle management (Radarr, Sonarr, Bazarr) | Opt-in profile | `--profile media-management` | Disabled; empty config dirs; loopback only; mount guard ON |
| Authorized Usenet download & indexer hub (SABnzbd, Prowlarr) | Opt-in profile | `--profile usenet` | Disabled; zero preconfigured providers/indexers; loopback only |
| Request frontend (Seerr, unpatched upstream) | Opt-in profile | `--profile requests` | Disabled; empty config; loopback only; no third-party patches |
| Retention rules engine (Maintainerr) | Opt-in profile | `--profile retention` | Disabled; media `:ro,rslave`; loopback only; user defines rules |
| Quality profile sync (Recyclarr, one-shot) | Opt-in profile | `--profile quality-profiles` / `templates/recyclarr/` | Disabled; neutral starter skeleton only; no bundled profiles or keys |
| Reverse proxy (Caddy `2.11.9-alpine`) | Opt-in profile | `--profile proxy` / `templates/caddy/Caddyfile.example` | Disabled; binds strictly to `127.0.0.1:8088/8448`; own domain/TLS only |
| Local API wiring helper (`bootstrap_stack.py`) | Implemented (stdlib) | `scripts/bootstrap_stack.py` | Dry-run default; never touches indexers/Usenet servers or echoes keys |
| Modular automation daemon (`media-sync`) | Implemented (stdlib) | `--profile automation` / `scripts/media_sync.py` | **Dry-run & proposal-only**; all active tasks default `false` |
| 14 opt-in automation task loops | Implemented (stdlib) | `scripts/toolkit/sync_tasks.py`, `scripts/toolkit/sync_collections.py` | `MEDIA_SYNC_ENABLE_*=false`; mutations require triple opt-in + fail-closed guards; deletion/access/collection sync enforce concrete `plan_sha256` + cap + atomic pre-write snapshots |
| Optional Jellyfin branding/CSS & client configurator | Implemented (opt-in) | `scripts/jellyfin_config.py`, `templates/jellyfin/` | Dry-run default; CSS safety check (no `javascript:` or external `@import`); `plan_sha256` + `0600` pre-write backup + `--rollback-preview` |
| Automatic 3-stage permanent retention (NO extra quarantine wait) | Implemented (opt-in) | `scripts/toolkit/sync_auto_retention.py` | Default OFF; requires `ENABLE_AUTO_RETENTION` + `CONFIRM_IRREVERSIBLE` + `RETENTION_DELETE_ENABLED` + `DRY_RUN=false` + `--apply`; 80/90/95% hysteresis, 60d initial-import (no upgrade reset, no fallback), binge/favorite/tag/stream/Maintainerr/JIT checks, max 1/cycle, immediate disk reclamation via `*arr` API, Stage-3 SAB pause/resume |
| Season-level retention (proposal-only + optional reversible quarantine) | Implemented (opt-in) | `scripts/toolkit/sync_retention.py`, `scripts/toolkit/sync_season_quarantine.py`, `scripts/season_quarantine.py` | Both default `false`; quarantine moves verified same-device files (`os.rename`, disk space NOT freed until purge) after `plan_sha256`, expiry, `0600` manifest + journal persist, and live re-check; supports `--action restore|resume` and separate hash-gated `--action purge` |
| Live-updated Discord progress cards (edit-in-place) | Implemented (opt-in) | `scripts/toolkit/sync_live_cards.py` | `MEDIA_SYNC_LIVE_CARDS_ENABLED=false`; `minimize_data=true`, redirect-free, Discord host allowlist, allowlisted `https://` posters + DNS check, `429`/`5xx` backoff, burst cap |
| Explicit Jellyfin user access sync | Implemented (opt-in) | `scripts/toolkit/sync_access.py` / `templates/media-sync/access-map.example.json` | `MEDIA_SYNC_ENABLE_ACCESS_SYNC=false`; rejects wildcards/duplicates/admin edits/unknown folders; binds `plan_sha256` to server/user/policy + atomic pre-write snapshot |
| Event & progress cards (generic JSON / opt-in Discord) | Implemented | `scripts/toolkit/sync_cards.py` | Secret-sanitized, deduplicated, mock demo mode (`--mock-demo`, `--pipeline-markdown`) |
| Import health, dedup, retry circuit-breaker, consistency audit | Implemented | `scripts/toolkit/sync_media_ops.py` | Read-only classification & proposals; TTL claims |
| 3-stage storage retention safeguards (`80/90/95%`) | Implemented | `scripts/toolkit/sync_retention.py` | **No deletion** unless triple opt-in (`apply` + `MEDIA_SYNC_DRY_RUN=false` + `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true`) + JIT probe; protects tags/favorites/active streams; fail-closed on missing mount/API data |
| Queue monitoring, dynamic throttling, tuning diff | Implemented | `scripts/toolkit/sync_queue.py` | Throttle disabled by default (`SAB_THROTTLE_ENABLED=false`) |
| Local read-only Web Control Panel (Phase 1, plan-only) | Implemented (stdlib, no CDN) | `scripts/web_panel.py`, `scripts/web_panel_static/` | Loopback `127.0.0.1:8787` only; token + `HttpOnly`/`SameSite=Strict` + CSRF + Host/Origin checks; zero apply/start/shell/Docker-socket routes |
| Guided interactive Linux installer & JSON schema/engine | Implemented (stdlib) | `scripts/install.py`, `scripts/toolkit/installer_core.py`, `scripts/toolkit/installer_schema.json`, `scripts/toolkit/installer_i18n.py` | Dry-run default; DE/EN CLI (`--lang en\|de`, EN default, canonical JSON); optional `--start-stack` (default NO); zero secrets stored/logged; preserves existing `.env` |
| Guided setup wizard (legacy-compatible helper) | Implemented | `scripts/setup_wizard.py` | Dry-run default; never prompts for or logs secrets |
| GPU transcoding overlays (Intel / generic VA-API / NVIDIA) | Overlays | `compose/gpu-*.yml` | Not enabled by default; syntax checked only |
| Optional CPU thermal limiter (Linux `cpufreq`/`hwmon`) | Implemented (opt-in) | `compose/thermal-linux-example.yml`, `host/systemd/cpu-thermal-limit.service.example` | Dry-run default (`THERMAL_APPLY=false`) |
| Optional EBML media integrity guard & hooks | Implemented (opt-in, stdlib) | `compose/integrity-hooks.yml`, `scripts/media_integrity_guard.py`, `scripts/sab_integrity_hook.py`, `scripts/arr_post_import_hook.sh` | Default OFF (not mounted in base Compose); non-destructive; `unclear` exits `0`; `.media_integrity_blocked` honored by `media-sync` |
| Monitoring & logs (socket-proxy, Beszel, Dozzle) | Opt-in profile | `--profile monitoring` | Disabled; `socket-proxy` GET-only; loopback only |
| Update collector (Diun) + read-only update report | Implemented | `--profile updates` / `scripts/container_update_report.py` | Notification only; auto-updates permanently off |
| Opt-in host OS maintenance helper | Implemented | `scripts/host_maintenance.py` | Dry-run default; empty trusted-origin allowlist fails closed; reboot disabled |
| Backup & safe restore (online SQLite + tar-slip/symlink guards) | Implemented | `scripts/backup_configs.sh`, `scripts/restore_from_backup.sh` | `.env` excluded & pruning off by default; generic optional `rclone` |
| Autoheal (`docker.sock` RW) | Opt-in profile | `--profile autoheal` | Disabled; label opt-in (`autoheal=true`); see [SECURITY.md](SECURITY.md) |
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
- **Pure Python stdlib:** All helper scripts, `media_sync.py`, and `setup_wizard.py` require zero third-party pip packages.

## Common Commands

```bash
# Optional local read-only / plan-only Web Control Panel (127.0.0.1:8787 only)
python3 scripts/web_panel.py

# Mock event & progress cards (zero network/filesystem changes)
python3 scripts/media_sync.py --mock-demo

# Validate media-sync environment config (read-only)
python3 scripts/media_sync.py --config-check

# Run one read-only media-sync cycle
python3 scripts/media_sync.py --once --dry-run

# Isolated unit, integration, and Compose validation tests
./scripts/run_tests.sh

# Read-only health check & own-media audit
python3 scripts/healthcheck.py --data-dir ./runtime/data --media-dir ./runtime/media --jellyfin-url http://127.0.0.1:8096
python3 scripts/media_audit.py /path/to/your-media --type movie --probe
python3 scripts/media_integrity_guard.py check-file /path/to/video.mkv --json

# SQLite-consistent backup & safe restore previews
./scripts/backup_configs.sh --dry-run
./scripts/restore_from_backup.sh --dry-run /path/to/backup.tar.gz

# Read-only container update report & Docker maintenance dry-run
python3 scripts/container_update_report.py --dry-run
./scripts/docker_maintenance.sh --dry-run
```

## Documentation

| File | Contents |
| :--- | :--- |
| [QUICKSTART.md](QUICKSTART.md) | Wizard & manual setup, mount guard, enabling all opt-in profiles, upstream links |
| [FIRST_RUN.md](FIRST_RUN.md) | Service-to-service wiring order, Single- vs. Two-Tier storage, LAN/proxy snippet, upgrade/rollback |
| [AI_SETUP.md](AI_SETUP.md) | Optional privacy-safe AI setup prompt covering modular profiles & `media-sync` |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Subsystem architecture, `media-sync` modules, storage model, compatibility matrix |
| [SECURITY.md](SECURITY.md) | Threat model, loopback defaults, opt-in risks (`docker.sock`, downloader/ARR APIs) |
| [BACKUP_RESTORE.md](BACKUP_RESTORE.md) | Consistent SQLite backup/restore, tar-slip/symlink guards, optional encrypted `rclone` |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | Referenced (not bundled) upstream projects & official documentation links |
| [LICENSE](LICENSE) | MIT License (`Copyright (c) 2026 NeroDev04`) |

## Honest Limitations & Tested Status

- **Verified in CI / this environment:** Linux `x86_64`, Python `3.12` (stdlib only), GNU Bash `5.2`, Docker Compose `v2.40+`; **150/150** isolated tests (including local read-only Web Control Panel security/parity/API tests, DE/EN installer i18n parity, opt-in EBML integrity guard & SABnzbd/ARR hook tests, opt-in automatic 3-stage retention time-progression tests, reversible season quarantine/restore/resume/separate-purge tests, daemon shutdown restore, SABnzbd 5.x `set_config` response-shape regression tests, Jellyfin 12 boot polling, and in-process HTTP contract tests for opt-in `media-sync` tasks, `jellyfin_config.py`, `sync_collections.py`, orphan alias import, live Discord progress cards, and explicit Jellyfin access sync — **not** live upstream mutations for contract-only tasks); ShellCheck (`--severity=error`); Compose validation across base + **13 profiles / 20 services + 5 overlays**; hardened `media-sync` container builds (with/without `INSTALL_FFMPEG=true`); clean-host **Single-Tier & Two-Tier E2E**; **optional profiles E2E** (`bazarr`, `seerr`, `maintainerr` `:ro` media, `caddy` local `:80` proxy check without ACME, `socket-proxy` GET-only `405`, `beszel`, `dozzle`, `diun`, `autoheal`, `code-server`, and `recyclarr:9.1.0` CLI smoke); and **live local API E2E** (`bootstrap_stack.py`, `media-sync` reads/auth-isolation/missing-mount, Jellyfin 12 `access_sync` + branding + `user_watch_items` + live `BoxSet` removal preserving synthetic Movie & `.mp4`, SABnzbd 5.2.0 `speedlimit` + `misc` tuning apply/restore + `pause`/`resume` + `is_throttled` + `queue_control` dry-run, Radarr `qualityprofile` + `manualimport` + `unfound_movies` reads, hybrid real-fs season quarantine/restore, auto-retention fail-closed dry-run check, and **Recyclarr v9.1.0 `sync --preview` (`exit 0`, zero deprecation warning)**).
- **Web Control Panel (Phase 1) limits & planned next phase:** `scripts/web_panel.py` is intentionally read-only / plan-only (no apply, start, stop, delete, update, shell, or raw Docker socket endpoints). Locally authorized apply/start actions and optional API wiring via `scripts/bootstrap_stack.py` are planned for a later phase and are **not** active yet. Visual browser rendering in Chrome/Chromium should be smoke-tested interactively on a desktop browser (this headless CI/host environment has no browser binary).
- **Not runtime-verified / excluded:** `beszel-agent` (requires hub key/token), `remote-cloudflare`, `remote-tailscale`, Caddy external ACME/Let's Encrypt TLS, live Discord webhook delivery, live upstream mutations for `*arr` import/delete, Seerr, Maintainerr, `sab_queue_control` purges, and full live Sonarr episode-file quarantine (contract/hybrid tested only), `arm64`/`aarch64`, macOS/Windows/Podman, hardware GPU transcoding overlays, `cpu_thermal_limit.py` on physical sensors/cpufreq, `host_maintenance.py --apply` with real `apt`, real Usenet providers/indexers, real downloads, real `*arr` media deletions, custom branded themes/banners, binary patches, private `ScheduledTasks/*.js`, Seerr role-specific permission sync, `usenet_cleanup.emergency()` blind wipe, and proprietary client homescreen YAML. Note: `recovery_log` is metadata/request recovery only (`deletion_sync` uses `deleteFiles=false`), whereas `sync_season_quarantine.py` / `scripts/season_quarantine.py` provides true reversible same-device file quarantine & restore.
- `scripts/backup_configs.sh` uses GNU `tar` options (`--transform`, `--warning=no-file-changed`).
- `templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example` modifies a binary inside `linuxserver/jellyfin` and must be re-tested after every Jellyfin image update.
- Official third-party docs should be consulted before configuring Usenet providers, indexers, quality profiles, or request workflows.
