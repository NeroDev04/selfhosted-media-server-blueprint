# Changelog

English | [Deutsch](CHANGELOG.de.md) | [← Back to README](README.md)

All notable public changes to **Self-Hosted Media Server Blueprint** are documented here. All releases are **public pre-releases (Beta)** — not stable production releases.

> [!IMPORTANT]
> **Lawfully obtained/authorized media only.** Zero credentials, zero preconfigured providers or indexers, zero real media, and zero private host topology. Start in an isolated test environment with synthetic media and keep dry-run / default-off safety gates enabled.

---

## Unreleased (since `v0.4.0-beta.2`)

- **Hardening & resilience (`#85`):** Neutral portable `${<SVC>_OOM_SCORE_ADJ:-0}` across all 20 services + thermal overlay (rootful suggestions commented in `.env.example`, zero extra capabilities), bounded persistent `pending_alerts` retry queue in `media_integrity_guard.py watch` (`0600`+`fsync`), lock-free `media_sync.py --once --dry-run` + heartbeat `fsync`, and `backup_configs.sh` `BACKUP_DEV`/`CONFIG_DEV`/`DATA_DEV != MIRROR_DEV` guard + `MIN_SQLITE_DBS=0` warning.
- **Decisions, retention & runtime hygiene (`#86`, `#87`):** Deprecated/removed unused `SSD_EMERGENCY_FREE_GB` (non-fatal `--config-check` warning), documented `build_panorama_embed_payload()` as a read-only preview helper, hardened `sab_queue_control` (`active_target_nzos`, `series_aliases`, `episode_by_nzo`), `sync_auto_retention` (`exhausted_alert` / Stage-1/2 resume persistence), and wired `MissingItemTracker.prune()` into `MediaSyncRuntime.run_cycle()`.
- **Opt-in first-run presets & checklists (`#88`):** Added `--delay-bypass-cf-score`, `--arr-remove-completed`, `--arr-remove-failed`, `--prowlarr-anime-categories`, `--sab-safety`, `--bazarr-defaults`, Jellyfin resume/metrics allowlist keys, Seerr least-privilege checklist, `templates/maintainerr/` non-executable rule reference, and Recyclarr naming-coordination docs.
- **Schema `1.1.0`, Web Panel parity & docs (`#89`):** Bumped `installer_schema.json` to `1.1.0` (backwards-compatible with `1.0.0`, adding `MEDIA_SYNC_LANG`, `NOTIFY_LANG` fallback, `MEDIA_SYNC_INSTALL_BANNERS`, `MEDIA_SYNC_LIVE_CARDS_MODE`, `MEDIA_SYNC_LIVE_CARDS_SHOW_REQUESTER`, `MEDIA_SYNC_LIVE_CARDS_SHOW_STORAGE`, `MEDIA_SYNC_LIVE_CARDS_POSTER_HOSTS`, `RECYCLARR_MEM_LIMIT`), added `string` option support in both CLI & Web wizards, kept 21 `*_OOM_SCORE_ADJ` keys on `EXPERT_COMPOSE_ONLY_ALLOWLIST`, mirrored all 14 bootstrap opt-ins in `scripts/web_panel.py`, added static parity test `tests/test_wp4_parity.py`, extended Playwright visual E2E, and synced EN/DE documentation.
- **Supply-chain pins, `diun` liveness & CodeQL `#17` (WP-5 candidate):** Pinned `python:3.12.16-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc` (verified OCI index for `linux/amd64` + `linux/arm64`) in `compose/media-sync.Dockerfile`, `compose/thermal-linux-example.yml`, `.env.example`, CI, and `tests/update_stack_e2e.sh`; replaced `diun --version` with built-in `diun healthcheck` (gRPC + scheduler liveness, zero registry requests); fixed BusyBox `awk` JSON backslash escaping in `scripts/diun_collect.sh` (reproduced in `crazymax/diun:4.34.0` and `python:3.12.16-alpine`); replaced the polynomial-ReDoS regex in `scripts/bootstrap_stack.py` (`CONFIG_DIR ... is outside authorized root ...`) with O(n) linear parsing. **Pillow security update (`PR-SUP-01`, `2027-01-02`):** Bumped optional `requirements-banners.txt` from `pillow==13.0.0` to `pillow==13.1.0` (verified native `cp312` `manylinux`/`musllinux` wheels & SHA-256 digests for `amd64` + `arm64`; fixes `ImageMath` `I`-mode division/modulo overflow by `-1` via upstream Pillow PR `#10641` for `CVE-2026-137940` / `GHSA-rr9w-vmjp-9cg9`). As of `2027-01-02`, the GitHub advisory still lists `<= 13.0.0` with `first_patched_version: null`; Dependabot `#1` is not manually dismissed.

---

## `v0.4.0-beta.2` (Pre-release — 2026-12-29)

**Status:** Public Beta pre-release (**not** `latest` / stable; no production guarantee)
**Base commit range:** [`v0.4.0-beta.1...c5bec7b`](https://github.com/NeroDev04/selfhosted-media-server-blueprint/compare/v0.4.0-beta.1...c5bec7b12d44a1cc196ab85cc4b802e2303002d0) (56 merged PRs, `#28`–`#83`; `119 files changed, 37462 insertions(+), 1512 deletions(-)`)

### Highlights

- **Backup & Restore Release-Blocker Fix (`#49`, `#50`, `#81`):** Preserves `compose/`, `scripts/`, and `host/` subdirectories (eliminating root flattening and same-name `README.md` collisions), adds Phase-1 symlink/type-conflict guards, avoids `rclone listremotes` `SIGPIPE`, verifies uploads before pruning, and backs up/restores `requirements-banners.txt` so `docker compose build media-sync` succeeds straight from a restored tree.
- **First-Run Wiring, Presets & Service Checklists (`#28`–`#32`, `#34`, `#77`–`#80`):** Adds opt-in conservative presets for Radarr `7.x` / Sonarr `4.x` / SABnzbd `5.x` (`SAB` presets ordered before `*arr` clients), optional Recyclarr `9.x` TRaSH `trash_id` reference generator + tuning (`--profile-variant`, `--audio-tier`, `--codec-pref`, `--exclude-dv-no-hdr`, `--naming jellyfin-id`, default `RECYCLARR_MEM_LIMIT=384m` + doctor warning `<384m`), opt-in `--bazarr-link` / Web Panel `bazarr_link` (0 providers), `SERVICE_SETUP.md`/`SERVICE_SETUP.de.md` checklists, `CONFIG_DIR` precedence fix under `--authorized-data-root`, and shared port-conflict/collision checks.
- **Jellyfin 12 Real-Time & First-Import Scan (`#51`, `#52`, `#53`):** Uses `Authorization: MediaBrowser Token=...`, adds opt-in `EnableRealtimeMonitor=true` + read-only doctor check, introduces one-time `MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN=true` after the first real import into an empty local library (forwarded in Compose; dry-run creates zero state files).
- **Retention, Healing, Import, Cleanup & Parity Hardening (`#44`–`#48`, `#54`–`#66`, `#68`–`#75`):** Closes P0–P2 parity findings across Maintainerr `3.34.0` contract & zero-rule-group exclusions (removing the legacy deletion side-path), strict Seerr ID/request guards, monotonic task cadences & alert retry persistence, import/orphan/quality precedence, fail-closed retention of unlinked SABnzbd queue slots without provenance, strict `*arr` tag ID checks, `HTTPError.close()`, no-proxy/no-redirect HTTP defaults, `MEDIA_SYNC_LANG`, and `update_stack.py` DE/EN blockers + real flock test.
- **Discord Card Styles & Optional Cinema Banners (`#33`, `#37`–`#43`, `#69`–`#71`):** Adds `DISCORD_CARD_STYLE=modern|classic` (`modern` default), grouped pipeline cards, generic `960×200` storage banners and secondary lockout/orphan alerts, and strictly optional `MEDIA_SYNC_INSTALL_BANNERS=false` (`pillow==13.0.0`, `attachment://hero.png`, `keep_hero` skip without re-render/re-upload, SSRF/5 MiB/12 MP guards, `400`/`413` text fallback).
- **Compose Hardening (`#76`):** Least-privilege defaults for `dozzle`, `caddy`, and `autoheal` (plus `caddy` in example maintenance policy).
- **Native Dual-Arch CI, Visual Browser E2E & Clean-Host Installer E2E (`#35`, `#36`, `#67`, `#82`, `#83`):** Native `ubuntu-24.04` (`amd64`) & `ubuntu-24.04-arm` (`arm64`) matrices (all 21 pinned image manifests verified), **404/404** tests with **0 skips in CI** (Pillow/`ffmpeg`/`ffprobe`/Noto installed strictly in CI), Playwright visual browser E2E (`e2e-visual-browser.yml`), refreshed EN/DE docs & `AI_SETUP.md`, and the new `e2e-installer` clean-host job in `e2e-clean-host.yml`.

### Upgrade Instructions (from `v0.4.0-beta.1`)

1. **Back up first:** Run `./scripts/backup_configs.sh` and keep a separate `0600` copy of your local `.env` (`.env` is excluded from archives by default). Older archives created before PR `#81` without `requirements-banners.txt` still restore cleanly — before rebuilding `media-sync` from such an archive, copy `requirements-banners.txt` from the **exact matching repository version/commit** into `TARGET_DIR`.
2. **Pull & inspect:** Update your checkout cleanly and compare `.env.example` for new optional keys (existing `.env` values are never overwritten automatically). If your existing `.env` still sets `RECYCLARR_MEM_LIMIT=128m`, raise it manually to `384m` (`install.py --doctor` warns below `384m`).
3. **Rebuild `media-sync` (required when `automation` is enabled):** Run `docker compose --profile automation build media-sync && docker compose --profile automation up -d --no-deps media-sync` so a cached older image does not miss new modules such as `sync_first_import_scan.py`.
4. **Validate before restarting other services:** Run `./scripts/run_tests.sh`, `docker compose config --quiet`, and `python3 scripts/install.py --doctor`.
5. **Safe defaults remain unchanged:** Every new feature and risky option starts **OFF / dry-run**:
   - `compose/media-sync.Dockerfile` omits `--apply`, so `MEDIA_SYNC_DRY_RUN=false` alone intentionally stays dry-run until `--apply` is also passed via a local Compose override (`command: ["python", "-u", "/app/media_sync.py", "--apply"]`; validated example in [FIRST_RUN.md](FIRST_RUN.md)).
   - All `MEDIA_SYNC_ENABLE_*` task loops (except `MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN=true`, which respects dry-run), `MEDIA_SYNC_RETENTION_DELETE_ENABLED=false`, `MEDIA_SYNC_ENABLE_AUTO_RETENTION=false`, `MEDIA_SYNC_ENABLE_SEASON_QUARANTINE=false`, `MEDIA_SYNC_ENABLE_SCAN_GUARD=false`, `MEDIA_SYNC_INSTALL_FFMPEG=false`, and `MEDIA_SYNC_INSTALL_BANNERS=false` remain safe defaults.
   - `scripts/web_panel.py` stays read-only / plan-only / bootstrap-preview-only without `--enable-apply`; `--bazarr-link` / `bazarr_link` is strictly opt-in (0 providers); Seerr and Maintainerr stay guided checklists.
   - `recyclarr:9.1.0` note: on DE-1080p, `28` Quality Sizes may remain pending after the first `sync`; a second `sync` resolves them so `sync --preview` reports `0/0/0` (DE-4K reached `0/0/0` immediately).
6. **Controlled container updates (optional):** Use CLI-only `python3 scripts/update_stack.py --services <svc> --target <svc>=<repo>:<tag>@sha256:<digest>` (dry-run default) and never downgrade SQLite DBs blindly after upstream migrations.

### Tested Paths

- **Unit, integration & static checks (native `amd64` + `arm64`, Python `3.12` stdlib runtime, GNU Bash `5.2`, Docker Compose `v2.40+`):** **404/404** isolated tests with **0 skips in CI** (local runs without `ffmpeg`/`ffprobe` skip `test_real_ffprobe_sample_rejection`), Compose validation (base + 13 profiles / 20 services + 5 overlays), ShellCheck (`--severity=error`), CodeQL (`actions`, `python`, `javascript-typescript`).
- **Dual-arch CI E2E workflows (`amd64` + `arm64`):**
  - `Clean-Host E2E Smoke Test`: `e2e-single-tier`, `e2e-two-tier` (separate ext4 loopback), and **`e2e-installer`** (`tests/installer_clean_host_e2e.sh`: `--plan` 0 writes, refusal gates, plain `--apply --yes`, explicit Jellyfin-only `--start-stack`, `--doctor`, idempotent secret preservation, interrupted apply/`--resume`, modular `media-management,usenet,automation` + `integrity-hooks` with synthetic keys & clean teardown).
  - `CI`: `validate`, hardened `container-smoke` (stdlib, `INSTALL_FFMPEG=true`, `INSTALL_BANNERS=true`), `web-panel-apply-e2e`, `update-stack-e2e`.
  - `Optional Profiles E2E`: `bazarr`, `seerr`, `maintainerr` (`:ro`), local `caddy` (no ACME), internal GET-only `socket-proxy`, `beszel` + `beszel-agent`, `dozzle`, `diun`, non-root `autoheal`, `code-server`, `recyclarr:9.1.0` CLI smoke.
  - `Live API Bootstrap & media-sync E2E` and `Visual Browser E2E` (`playwright==1.66.1`, synthetic `EN`/`DE`, `1280×800` & `390×844` 14-day CI artifacts).
- **Additional user-reported live ARM64 rootful verification (synthetic data):**
  - **BP87r (`c873cef`):** 979 restored files, 9/9 real service DBs (`quick_check`), paths/hashes/modes, 5 negative fail-closed cases, legacy restore without `requirements-banners.txt`, fresh `media-sync` build, Jellyfin login/favorite/resume/HTTP 206 passed.
  - **BP88:** fresh Pillow/`ffprobe` `media-sync` image, synthetic `*arr`/SAB imports (identical hash), `first_import_scan` verified in `4 s` (`0600` state, 0 extra scans after restart), `MEDIA_SYNC_DRY_RUN=false` without `--apply` stayed dry-run, `10 MiB` playability floor (`media_server_checks.py`) confirmed, local Discord transport `POST`/`429`/clamp/recovery/`PATCH` without PNG re-upload + Noto umlauts passed (**no new live Discord API test**), Recyclarr `384m` DE-1080p (`28` Quality Sizes pending → 2nd sync `0/0/0`) & DE-4K (`0/0/0`), `integrity-hooks`, and `code-server` passed.

### Known Honest Limitations

- **Public Beta (pre-release):** Not a stable production release and not marked `latest`.
- **Open moderate Dependabot alert (`#1`):** `pillow` in optional `requirements-banners.txt` — [`GHSA-rr9w-vmjp-9cg9`](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9) (*medium*: `ImageMath` integer division/modulo hardware exception). Not suppressed/dismissed; `sync_banners.py` does not call `ImageMath`, and `pillow` is only installed with `MEDIA_SYNC_INSTALL_BANNERS=true`.
- **External credentials / accounts (not CI-verified):** Live Discord webhook API delivery (local transport mock tested only in BP88), `beszel-agent` hub pairing, `remote-cloudflare`, `remote-tailscale`, external Caddy ACME/Let's Encrypt TLS, real Usenet providers/indexers, and copyrighted/live downloads.
- **Hardware / platform / rootless limits:** Hardware GPU transcoding overlays, `cpu_thermal_limit.py` on physical sensors, real `host_maintenance.py --apply`, macOS/Windows/Podman, and full **rootless Docker (`PUID > 0`)** support (**standard rootful Docker remains recommended**; see [FIRST_RUN.md](FIRST_RUN.md#9-rootless-docker-notes--upstream-log-hygiene)).
- **Contract-/hybrid-only & deliberate safety boundaries:** Live destructive `*arr` `auto_retention` deletions, Seerr/Maintainerr live mutations, `sab_queue_control` purges, and full live Sonarr episode-file quarantine remain contract-/hybrid-tested only. Automatic deletion of unlinked SABnzbd queue slots without provenance is intentionally disabled. Scan Guard cannot pause `LibraryMonitor` (`inotify`), manual UI scans, or `*arr` internal rescans. Controlled updates are CLI-only. Treat `*arr` container logs as sensitive (Sonarr `4.0.20` may log `apikey` on HTTP errors).

---

## `v0.4.0-beta.1` (Pre-release — 2026-12-27)

**Status:** Public Beta pre-release (**not** `latest` / stable; no production guarantee)
**Base commit range:** [`v0.3.0-beta.1...0e7117e`](https://github.com/NeroDev04/selfhosted-media-server-blueprint/compare/v0.3.0-beta.1...0e7117ee1f4caa26270ecf9998dcab4b0e46ada5) (17 merged PRs, `#10`–`#26`; `58 files changed, 20579 insertions(+), 194 deletions(-)`)

### Highlights

- **Guided DE/EN Linux Installer (`#12`, `#13`, `#14`):** Interactive and non-interactive `scripts/install.py` powered by the versioned `installer_schema.json` (`1.0.0`), pure stdlib `installer_core.py`, and DE/EN catalogs (`--lang en|de`, EN default, canonical JSON). Dry-run default, `0600` `.env`/state writes preserving existing secrets, and separate default-NO `--start-stack` readiness gate.
- **Read-Only Doctor & Atomic Recovery Journal (`#18` — Roadmap `#1` + `#7`):** `scripts/install.py --doctor [--lang en|de] [--json]` (exit codes `0` healthy, `1` unhealthy/inconsistent, `2` incomplete, `3` unknown/not_installed) with strict HTTP probe semantics and no false-positive port conflicts, paired with atomic `0600` `<state>.recovery.json`, exclusive `fcntl.flock`, and explicit `--resume`.
- **Loopback Web Control Panel (`#15`, `#20`, `#21`, `#22`, `#23` — Roadmap `#3` + `#4`):** Pure stdlib, CDN-free UI (`scripts/web_panel.py`, `scripts/web_panel_static/`) strictly bound to `127.0.0.1` / `::1` with zero CORS, token + `HttpOnly; SameSite=Strict` + CSRF + strict `Host`/`Origin`/CSP. **Read-only / plan-only / bootstrap-preview-only by default (`404` on mutating routes).** Opt-in CLI flag `--enable-apply` enables two-step nonce- and `plan_sha256`-gated local apply, separate readiness-gated stack start, and `bootstrap_stack.py` v2 API-link apply (in-memory key discovery only, `.env` untouched, `0` indexers, Seerr/Bazarr guided manual) — still zero stop/down/prune/update/shell/Docker-socket routes.
- **Idempotent API Wiring v2 (`#19` — Roadmap `#2`):** `scripts/bootstrap_stack.py` v2 adds `O_NOFOLLOW`, ownership/mode/size-capped, DTD/entity-rejected `--discover-keys` (manual `.env` wins), Prowlarr→Radarr/Sonarr app links (**0 indexers**, **0 Usenet servers**), proxy-disabled redirect-free SSRF guards, recovery-journal gating, and guided manual hints for Seerr and Bazarr.
- **Controlled Digest-Pinned CLI Updates (`#25` — Roadmap `#5`):** CLI-only `scripts/update_stack.py` (dry-run default, no Web Panel route) enforces immutable `repo[:tag]@sha256:<64hex>` targets or `--diun-pending`, exclusive lock + recovery/symlink checks, fail-closed active stream/queue/import checks, verified `backup_configs.sh` + `0600` `.env` backups, sequential `--no-deps --pull never` recreates preserving sibling containers, strict health/HTTP probes, preserved previous images, and DE/EN rollback guidance.
- **Opt-In Storage-Outage Scan Guard (`#26` — Roadmap `#6`):** `scripts/toolkit/scan_guard.py` (default OFF: `MEDIA_SYNC_ENABLE_SCAN_GUARD=false`) adds read-only `StorageGuard.snapshot_identity()` (`O_NOFOLLOW`, `st_dev`/`st_ino`/128-byte canary hash, `EIO`/`ESTALE` scandir probe, `extra_paths`), atomic `0600` state in `media_sync_state.json`, manual identity-confirmation hash on mismatch, stabilization hysteresis (`MEDIA_SYNC_SCAN_GUARD_STABLE_CYCLES=3`), deduplicated opt-in alerts, read-only doctor status, and optional live-verified reversible Jellyfin 12 `RefreshLibrary` trigger pause/restore (`MEDIA_SYNC_SCAN_GUARD_PAUSE_JELLYFIN_TASK=false`).
- **Opt-In EBML Integrity Guard & Hooks (`#11`):** Non-destructive stdlib EBML header checks (`compose/integrity-hooks.yml`, `scripts/media_integrity_guard.py`, `scripts/sab_integrity_hook.py`, `scripts/arr_post_import_hook.sh`; default OFF, not mounted in base Compose; `unclear` exits `0`).
- **Diun & Backup/Restore Hardening (`#10`):** Attached `diun` to the default network for registry reachability, skipped DB symlinks during backups, and rejected empty backup snapshots.
- **Documentation & Test Reliability (`#16`, `#17`, `#22`, `#23`, `#24`):** Product-page `README.md` / `README.de.md`, extracted `FEATURES.md` / `FEATURES.de.md`, public `ROADMAP.md` / `ROADMAP.de.md`, `setup_host.sh --create-canary` dual-path + dedup + separate-device refusal, accurate rootless Docker docs, UI/i18n polish (`/favicon.ico` `204`, scrollable mobile bootstrap table, live DE/EN re-translation), and stabilized Jellyfin 12 `BoxSet` timing in `tests/live_e2e_harness.py`.

### All Merged PRs Since `v0.3.0-beta.1`

- **#10** (`fd49720`) — `fix(updates,backup): fix diun registry networking and harden backup/restore guards`
- **#11** (`bf65951`) — `feat(integrity): add opt-in stdlib EBML integrity guard and hooks overlay`
- **#12** (`54fb64a`) — `feat(installer): add guided Linux installer with versioned schema and pure core engine`
- **#13** (`3e92622`) — `feat(installer): add opt-in readiness-gated stack start (default off)`
- **#14** (`ea99a79`) — `feat(i18n): add README.de.md and DE/EN language support for installer CLI`
- **#15** (`19153cf`) — `feat: add loopback-only read-only local Web Control Panel (Phase 1)`
- **#16** (`1471ec2`) — `docs: restructure READMEs as product pages and extract FEATURES reference`
- **#17** (`b4e54a0`) — `docs: publish prioritized EN/DE development roadmap`
- **#18** (`c28a39b`) — `feat(installer): add read-only doctor CLI and atomic 0600 apply recovery`
- **#19** (`c22bd22`) — `feat(bootstrap): add v2 safe key discovery, Prowlarr links, and SSRF guards`
- **#20** (`2f64047`) — `feat(web-panel): add opt-in locally authorized apply & start (#3)`
- **#21** (`940c8ee`) — `feat(web-panel): integrate bootstrap_stack v2 preview & gated apply (#4)`
- **#22** (`6af6012`) — `fix: address ARM64 rootless Docker & desktop/mobile browser E2E findings`
- **#23** (`9121686`) — `fix(web-panel,i18n,docs): polish mobile table, live DE/EN state, favicon, and rootless docs`
- **#24** (`fea7197`) — `test(e2e): settle Jellyfin 12 scan tasks around BoxSet create/delete`
- **#25** (`f378434`) — `feat(update): add controlled digest-pinned CLI updater scripts/update_stack.py (#5)`
- **#26** (`0e7117e`) — `feat(media-sync,doctor): add opt-in storage-outage scan guard (#6)`

### Upgrade Instructions (from `v0.3.0-beta.1`)

1. **Back up first:** Run `./scripts/backup_configs.sh` (and keep a separate `0600` backup of your local `.env`; `.env` is excluded from archives by default).
2. **Pull & inspect:** Update your checkout cleanly and review `.env.example` for the new optional keys (no existing `.env` values are overwritten automatically).
3. **Validate before restarting:** Run `./scripts/run_tests.sh`, `docker compose config --quiet`, and `python3 scripts/install.py --doctor`.
4. **Safe defaults remain unchanged:** Every new feature and risky option starts **OFF / dry-run**:
   - `scripts/web_panel.py` stays read-only / plan-only / bootstrap-preview-only unless you explicitly pass `--enable-apply`.
   - `scripts/install.py --start-stack` defaults to **NO**.
   - `MEDIA_SYNC_ENABLE_SCAN_GUARD=false`, `MEDIA_SYNC_SCAN_GUARD_PAUSE_JELLYFIN_TASK=false`, `MEDIA_SYNC_SCAN_GUARD_ALERTS_ENABLED=false`.
   - `compose/integrity-hooks.yml` is not mounted in base `docker-compose.yml`.
   - `scripts/update_stack.py` defaults to `--dry-run` and is CLI-only.
   - `MEDIA_SYNC_DRY_RUN=true`, `MEDIA_SYNC_ENABLE_AUTO_RETENTION=false`, `MEDIA_SYNC_RETENTION_DELETE_ENABLED=false`, and `MEDIA_SYNC_ENABLE_SEASON_QUARANTINE=false` remain unchanged.
5. **Apply controlled container updates (optional):** Use `python3 scripts/update_stack.py --services <svc> --target <svc>=<repo>:<tag>@sha256:<digest>` in dry-run first, then pass `--apply --confirm-plan <PLAN_SHA256>` only after verifying the backup and plan. Never downgrade SQLite DBs blindly after an upstream schema migration.

### Tested Paths

- **Unit, integration & static checks (Linux `x86_64`, Python `3.12` stdlib, GNU Bash `5.2`):** **179/179** isolated tests (`./scripts/run_tests.sh`), Compose validation (base + 13 profiles / 20 services + 5 overlays), ShellCheck (`--severity=error`), CodeQL (`actions`, `python`, `javascript-typescript`).
- **Container & E2E workflows:**
  - Hardened `media-sync` container builds (`INSTALL_FFMPEG=false` and `true`).
  - `web-panel-apply-e2e`: isolated minimal Compose apply+start via `--enable-apply` (`0600` files, only `jellyfin` started, zero token leaks).
  - `update-stack-e2e`: real isolated container dry-run, healthy digest-pinned update, verified SQLite backup, sibling preservation, and intentional HTTP-503 health-failure rollback.
  - `Clean-Host E2E Smoke Test`: single-tier (live SQLite backup/restore) and two-tier (separate ext4 loopback mount guard).
  - `Optional Profiles E2E`: `bazarr`, `seerr`, `maintainerr` (`:ro`), local `caddy` proxy check (no ACME), `socket-proxy` GET-only (`405`), `beszel`, `dozzle`, `diun`, `autoheal`, `code-server`, and `recyclarr:9.1.0` CLI smoke.
  - `Live API Bootstrap & media-sync E2E`: `bootstrap_stack.py` v2 + Web Panel bootstrap preview/apply/re-check against pinned Prowlarr/Radarr/Sonarr (`0` indexers, `.env` untouched), Jellyfin 12 readiness/`access_sync`/branding/`user_watch_items`/`BoxSet` removal + live `RefreshLibrary` trigger pause/restore round-trip, SABnzbd 5.2.0 tuning/throttle/`pause`/`resume`/`queue_control` dry-run, Radarr reads, hybrid real-FS season quarantine/restore, auto-retention fail-closed dry-run guard, and Recyclarr `v9.1.0 sync --preview`.
- **Separate manual ARM64 / browser verification (non-CI):** Ubuntu 26.04.1 ARM64, rootless Docker `29.10.2`, Desktop (`1280×800`) & Mobile (`390×844`) — PR #22 re-test (dual canaries, 6 healthy native containers, `doctor` exit `0`, fail-closed rootless discovery warnings, manual `SABnzbd` `host_whitelist`/categories flow) and post-PR #23 (`9121686`) UI/i18n polish check (`8/8 PASS`, zero console errors or secret hits).

### Known Honest Limitations

- **Public Beta (pre-release):** Not a stable production release; always validate locally with synthetic fixtures before touching real libraries.
- **Rootless Docker:** Container `PUID > 0` maps into `/etc/subuid` (observed `st_uid=524788` for `PUID=501`). Key discovery stays fail-closed (`EACCES` / unexpected owner) and host-created media root folders can fail with `HTTP 400` on `*arr` writes. `docker unshare` does not exist in Docker CLI (`podman unshare` is Podman-only). **Standard rootful Docker remains the recommended default.** See [FIRST_RUN.md](FIRST_RUN.md#9-rootless-docker-notes--upstream-log-hygiene).
- **Jellyfin manual steps:** Initial Jellyfin owner/library setup (and creating a Jellyfin API key if entered manually in `.env`) stays manual; `scan_guard.py`'s optional `RefreshLibrary` trigger pause requires a valid Jellyfin API key and explicit opt-in.
- **Bazarr & Seerr:** Intentionally report `manual_step_required` in `bootstrap_stack.py` v2 and the Web Panel (no unverified automated API mutations).
- **Controlled updates are CLI-only:** `scripts/update_stack.py` is intentionally absent from the Web Control Panel; no `:latest` tags, no automatic DB downgrades, and no blind `docker image prune`.
- **Scan Guard scope:** Cannot pause Jellyfin's real-time `LibraryMonitor` (`inotify`), manual UI-triggered scans, or `*arr` internal scheduled disk rescans (Radarr/Sonarr expose no safe per-task trigger-pause API equivalent to Jellyfin). It blocks all Blueprint-triggered scans, refreshes, imports, deletions, backlog searches, and Maintainerr/retention mutations fail-closed without creating fallback canaries or directories.
- **Upstream log hygiene:** Some upstream `*arr` releases (observed on Sonarr `4.0.20`) may log `apikey` query parameters unredacted in container logs on HTTP errors — treat container logs as sensitive.
- **Not CI-verified / excluded:** `arm64`/`aarch64` CI runners, macOS/Windows/Podman, CI browser binary (automated synthetic screenshots/browser E2E remain planned under Roadmap `#8`), clean-host installer E2E workflow, hardware GPU transcoding overlays, `beszel-agent`, `remote-cloudflare`, `remote-tailscale`, Caddy external ACME TLS, live Discord webhook delivery, live destructive `*arr` `auto_retention` deletions, live upstream mutations for contract-only `media-sync` tasks, `cpu_thermal_limit.py` on physical sensors, `host_maintenance.py --apply` with real `apt`, real Usenet providers/indexers, and copyrighted downloads.
- **Measured ARM64 `compact` headroom:** Bazarr idle RSS measured `~187.6–241 / 256 MiB` (recorded as a measurement; limits left unchanged).

---

## Earlier Pre-releases

- [`v0.3.0-beta.1`](https://github.com/NeroDev04/selfhosted-media-server-blueprint/releases/tag/v0.3.0-beta.1) — Feature-parity milestone (`auto_retention`, reversible `season_quarantine`, `deletion_sync` separation, security review fixes, 94 automated tests).
- [`v0.2.0-beta.1` – `v0.2.0-beta.8`](https://github.com/NeroDev04/selfhosted-media-server-blueprint/releases) — Initial public beta, Compose profiles, CI, Clean-Host E2E, optional profiles E2E, and live local API E2E foundation.
