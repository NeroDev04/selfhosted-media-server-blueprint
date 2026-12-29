# Public Development Roadmap

English | [Deutsch](ROADMAP.de.md) | [← Back to README](README.md)

This roadmap prioritizes the next engineering stages toward reliable, secure, **plug-and-play setup for own or lawfully obtained/authorized media** — while keeping personal providers, indexers, and user accounts strictly individual and locally managed.

> [!NOTE]
> **Status:** **All 7 prioritized roadmap milestones (`#1`, `#7`, `#2`, `#3`, `#4`, `#5`, `#6`, `#8`)**, the **Jellyfin 12 `BoxSet` timing test fix** (PR #24), the **standalone `install.py --apply --yes` clean-host E2E** (`tests/installer_clean_host_e2e.sh` in `e2e-clean-host.yml`, native `amd64`/`arm64`), and the **post-beta.2 hardening, preset & parity wave** (`oom_score_adj` expert defaults, `pending_alerts` integrity retry, dry-run lock-free `media_sync` + heartbeat `fsync`, backup device guards, opt-in presets across Radarr/Sonarr/Prowlarr/SABnzbd/Bazarr/Jellyfin, schema `1.1.0`, full Web Panel parity for all 14 bootstrap opt-ins, and static parity tests `tests/test_wp4_parity.py`) are **implemented** (see individual honest scope/limits below). Existing safe defaults and security boundaries remain unchanged on `main`.

## Non-Negotiable Principles & Security Boundaries

- **Zero preconfigured sources or indexers:** No bundled Usenet providers, torrent trackers, indexer lists, or copyrighted downloads.
- **Zero secrets in code, UI responses, logs, or state:** API keys, passwords, and tokens remain local in `0600` `.env` or upstream config files and are never echoed to the browser or git.
- **No raw Docker socket in the Web Control Panel:** The default mode stays strictly read-only / plan-only / bootstrap-preview-only; local apply, separate stack start, and bootstrap API-link apply require the explicit CLI flag (`--enable-apply`), loopback binding, CSRF/Host/Origin checks, single-use nonces, shared locks, and hash-bound confirmation (still zero raw Docker socket and zero stop/down/prune/update routes).
- **No unverified updates or `:latest` tags:** All services stay version- or digest-pinned; auto-updates remain off by default.
- **Fail-closed defaults & clean-room code:** Loopback-only (`127.0.0.1`) bindings, mount canary guards, dry-run previews, zero foreign code copying, and pure Python stdlib wherever possible.

## Prioritized Milestones

| Milestone | Items | Status | Goal |
| :--- | :--- | :--- | :--- |
| **1. Diagnostics & Safe Recovery** | **#1** Read-only `doctor` mode + **#7** `install_in_progress` marker & `--resume` | **Implemented** | Immediate beginner-friendly diagnosis and safe recovery after interrupted setups |
| **2. First-Run Auto-Wiring** | **#2** Optional idempotent `scripts/bootstrap_stack.py` v2 | **Implemented** *(opt-in `--bazarr-link`; Seerr/Maintainerr guided)* | Frictionless local wiring (root folders, tags, clients, Prowlarr→`*arr`) with **0 indexers** |
| **3. Authorized Web Apply/Start** | **#3** Opt-in `--enable-apply` in `scripts/web_panel.py` | **Implemented** *(opt-in `--enable-apply`)* | Controlled `.env` writes and readiness-gated stack start directly from the local panel |
| **4. Web Bootstrap Integration** | **#4** Preview & explicit apply gate for `bootstrap_stack.py` in the panel | **Implemented** *(opt-in `--enable-apply`)* | Complete first-run flow inside the loopback UI without exposing any secret values |
| **5. Controlled Stack Updates** | **#5** `scripts/update_stack.py` (dry-run default, image diff, health verify, rollback hint) | **Implemented** *(CLI-only)* | Reproducible, verifiable upgrades without `:latest` tags or blind image pruning |
| **6. Mount-Outage Scan Guard** | **#6** Opt-in library-scan inhibition in `media-sync` | **Implemented** *(opt-in)* | Protect library metadata when storage mounts disappear or flap |
| **7. Visual E2E & ARM64 Matrix** | **#8** Reproducible synthetic screenshots / browser E2E + ARM64 CI workflow | **Implemented** *(CI artifacts; no GPU runners)* | Verified UI regressions, honest anonymized previews, and native `amd64`/`arm64` coverage |

## Detailed Roadmap Items

### #1 — Read-Only `doctor` Diagnostic Mode *(Milestone 1, paired with #7)*
- **Status:** **Implemented** (`scripts/toolkit/installer_doctor.py`, `python3 scripts/install.py --doctor [--lang en|de] [--json]`; exit codes: `0` healthy, `1` unhealthy/inconsistent, `2` incomplete, `3` unknown/not_installed)
- **Honest limit:** Verified via synthetic fixtures, fake Compose runners, a local loopback HTTP test server, live ARM64 rootful verification (BP87r/BP88), and the native `amd64`/`arm64` `e2e-installer` clean-host CI job (`tests/installer_clean_host_e2e.sh`).
- **Value:** Gives beginners a single read-only command to inspect host prerequisites, incomplete install states, container health (`docker compose ps --format json`), HTTP reachability, and mount canaries — outputting actionable copy-paste fix commands without falsely flagging expected post-install port usage.
- **Effort:** Small
- **Dependencies:** None (paired with #7 so interrupted states are detected immediately).
- **Reusable modules:** `scripts/healthcheck.py`, `scripts/toolkit/installer_core.py` (`check_start_readiness()`), `scripts/toolkit/installer_i18n.py`.
- **Acceptance tests:**
  - Synthetic interrupted state triggers a clear non-zero warning/error with the exact `--resume` command.
  - Missing or `unhealthy` container returns non-zero exit code with concrete diagnostic hint.
  - Expected post-install ports do not emit false-positive conflict errors.
  - Output renders cleanly in both EN and DE (`--lang en|de`) without leaking secrets or private paths.

### #7 — Safe `install_in_progress` Recovery Marker & `--resume` *(Milestone 1, paired with #1)*
- **Status:** **Implemented** (sibling `0600` `<state>.recovery.json` + non-blocking exclusive `fcntl.flock` `<state>.lock` in `scripts/toolkit/installer_core.py`, preserving backward compatibility with legacy pure-config `installer-state.json`)
- **Value:** Records an atomic `0600` state transition around multi-step applies so interrupted runs cannot silently leave a half-configured stack behind.
- **Effort:** Small
- **Dependencies:** Paired with #1 (`doctor` surfaces the marker).
- **Reusable modules:** `scripts/toolkit/installer_core.py` (state JSON `0600`), `tests/test_installer.py`.
- **Acceptance tests:**
  - Simulated failure mid-apply leaves `install_in_progress: true` in the `0600` state file (zero secrets).
  - Running `install.py --resume` and `doctor` detects the incomplete marker cleanly.
  - Completing the resumed run clears `install_in_progress` idempotently without overwriting existing local secrets.

### #2 — Optional Idempotent `scripts/bootstrap_stack.py` v2 *(Milestone 2)*
- **Status:** **Implemented** (`--discover-keys` with `O_NOFOLLOW` path walk, ownership/mode/size caps, DTD/entity-rejected XML parsing, `allow_redirects=False`, SSRF host allowlist, recovery-journal gate, non-interactive `--apply --yes`, Prowlarr→Radarr/Sonarr with **0 indexers**).
- **Honest scope:** Seerr requires personal owner sign-in via Jellyfin first, and Maintainerr intentionally stays free of auto-created deletion rules — both stay guided checklists in [SERVICE_SETUP.md](SERVICE_SETUP.md). Bazarr basic Radarr/Sonarr wiring is strictly opt-in (`--bazarr-link` / Web Panel `bazarr_link`, 0 providers, `0600` backup, readback-verified); subtitle languages/providers remain manual.
- **Value:** Bridges the gap between "containers started" and "stack wired and ready to use" via optional dry-run-first linking: symlink-safe local `config.xml` API-key discovery (no echo), Prowlarr→`*arr` app registration, and Seerr→Jellyfin/`*arr` linking — strictly **0 preconfigured indexers or Usenet servers**.
- **Effort:** Medium
- **Dependencies:** #1 (readiness checks before attempting API calls).
- **Reusable modules:** `scripts/bootstrap_stack.py`, `scripts/toolkit/http_client.py` (`sanitize_text`), `scripts/toolkit/installer_core.py`.
- **Acceptance tests:**
  - Symlinked `config.xml` paths are rejected; regular files are read without ever printing API keys.
  - Second run against an already-wired live stack performs **0 mutating POST/PUT requests** (idempotent).
  - Verifies **0 indexers** and **0 Usenet servers** are created.
  - Per-service `401`/timeout failures are isolated and do not crash wiring of healthy services.

### #3 — Explicitly Locally Authorized Apply & Start in Web Panel *(Milestone 3)*
- **Status:** **Implemented** (CLI-only `--enable-apply` and `--authorized-data-root`, default `404` / read-only; two-step short-lived single-use nonce bound to session, action, `plan_sha256`, and config hash; server-fixed roots with traversal/symlink checks; `run_host_setup=False`; separate readiness-gated Start; isolated `web-panel-apply-e2e` CI job)
- **Honest scope:** Zero `stop`/`down`/`prune`/`remove-orphans`/`update`/`bootstrap-apply`/host-setup/raw Docker-socket routes. Apply/Start UI controls are verified via HTTP/static checks, isolated Compose E2E, and the Playwright browser E2E workflow (`tests/visual_browser_e2e.py`, `amd64` + `arm64`, synthetic data only).
- **Value:** Enables one-place local setup directly inside the browser while keeping `scripts/web_panel.py` strictly read-only / plan-only unless started explicitly with an opt-in flag (`--enable-apply`).
- **Effort:** Medium
- **Dependencies:** #1 and #7 recommended; separate confirmation nonce / `plan_sha256` binding.
- **Reusable modules:** `scripts/web_panel.py` (auth, CSRF, Host/Origin, CSP guards), `scripts/toolkit/installer_core.py` (`apply_plan()`, `check_start_readiness()`, `start_stack()`).
- **Acceptance tests:**
  - Without `--enable-apply`, mutating routes (`/api/apply`, `/api/start`) continue returning `404`.
  - With `--enable-apply`, missing CSRF, mismatched `Origin`, missing `CONFIRM`, or stale `plan_sha256` is rejected (`403`/`409`).
  - Valid authorized request creates a `0600` backup (when updating `.env`), preserves existing secrets, and starts only the exact selected profiles/overlays.
  - Zero secret values or private absolute host paths appear in HTTP responses or logs.

### #4 — Web Panel Preview & Apply Gate for `bootstrap_stack.py` *(Milestone 4)*
- **Status:** **Implemented** (`POST /api/bootstrap/preview` read-only default + `POST /api/bootstrap/apply` behind `--enable-apply`; shared `bootstrap_stack.py` v2 engine with proxy-disabled loopback HTTP, server-fixed ports & internal URLs, opt-in in-memory `discover_keys` under `authorized_data_root`, `.env` never modified, shared lock + drift re-check + single-use `"bootstrap"` nonce, **0 indexers**, optional `bazarr_link` with 0 providers, Seerr/Maintainerr guided, extended live CI E2E against pinned Prowlarr/Radarr/Sonarr)
- **Honest scope:** `#bootstrap-panel` preview and preset controls are verified via HTTP/static tests, live pinned-container API E2E in CI, and the Playwright browser E2E workflow (`tests/visual_browser_e2e.py`, `amd64` + `arm64`). Live browser-clicked Bootstrap Apply mutations are covered by the API E2E harness (no live upstream containers run inside the Playwright job).
- **Value:** Completes the local first-run flow inside the browser by displaying planned service links (secret-free) and letting the operator explicitly authorize `bootstrap_stack.py --apply`.
- **Effort:** Small–Medium
- **Dependencies:** #2 and #3.
- **Reusable modules:** `scripts/bootstrap_stack.py` (`run_bootstrap()` structured JSON output), `scripts/web_panel.py` (`--enable-apply` gate).
- **Acceptance tests:**
  - Preview endpoint returns planned links only and contains zero API keys or tokens.
  - Apply requires `--enable-apply`, valid CSRF, explicit confirmation, and matching `plan_sha256`.
  - Partial service failure (`401`/timeout) is reported cleanly per service without aborting healthy services.

### #5 — Controlled Stack Updates (`scripts/update_stack.py`) *(Milestone 5)*
- **Status:** **Implemented** *(CLI-only — no Web Panel update route)* (`scripts/update_stack.py`, `--dry-run` default, explicit `--services` + immutable `repo[:tag]@sha256:<64hex>` targets or `--diun-pending`, shared exclusive flock + `install_in_progress`/symlink/update-journal gates, fail-closed active stream/queue/import checks, mandatory verified `backup_configs.sh` + separate `0600` `.env` backup, sequential `--no-deps --pull never` recreate with sibling ID verification, health & strict HTTP probes, preserved previous images, DE/EN rollback guide with DB-migration caution, real isolated container E2E via `tests/update_stack_e2e.sh`)
- **Value:** Provides a dry-run-default update workflow with pre-checks (refuses incomplete state and symlinks), image tag/digest diff preview, scoped `pull`/`up -d` for selected profiles only, post-update health polling, and exact rollback commands.
- **Effort:** Medium
- **Dependencies:** #1 (`doctor`/health checks) and #7 (`install_in_progress` guard).
- **Reusable modules:** `scripts/container_update_report.py`, `scripts/toolkit/installer_core.py` (`start_stack()`), `scripts/healthcheck.py`.
- **Acceptance tests:**
  - Refuses to update when `install_in_progress: true` or symlinked config files are detected.
  - Displays exact before/after pinned image tags/digests (never encourages `:latest` or runs blind `image prune`).
  - Simulated post-update health failure exits non-zero and prints exact rollback steps using the previous pinned image references.

### #6 — Opt-In Mount-Outage Protection for Library Scans *(Milestone 6)*
- **Status:** **Implemented** *(opt-in `MEDIA_SYNC_ENABLE_SCAN_GUARD=false`; existing `StorageGuard` fail-closed checks remain ON)* (`scripts/toolkit/scan_guard.py`, `StorageGuard.snapshot_identity()`, atomic `0600` state inside `media_sync_state.json`, baseline `st_dev`/`st_ino`/canary hash identity pinning with manual confirmation hash on mismatch, stabilization hysteresis `MEDIA_SYNC_SCAN_GUARD_STABLE_CYCLES=3`, deduplicated opt-in outage/recovery webhook alerts, read-only doctor integration, and optional live-verified reversible Jellyfin 12 `RefreshLibrary` scheduled task trigger pause/restore via `MEDIA_SYNC_SCAN_GUARD_PAUSE_JELLYFIN_TASK=false`).
- **Honest scope:** Cannot stop Jellyfin's real-time `LibraryMonitor` (inotify), manual UI-triggered scans, or `*arr` internal scheduled disk rescans (Radarr/Sonarr expose no safe per-task trigger-pause API equivalent to Jellyfin); blocks all Blueprint-triggered scans, refreshes, imports, deletions, backlog searches, and Maintainerr/retention mutations fail-closed without creating fallback canaries or directories.
- **Value:** Prevents `media-sync` from triggering media-server library refreshes when a storage mount disappears or changes device, helping avoid accidental metadata churn during transient outages.
- **Effort:** Small
- **Dependencies:** None.
- **Reusable modules:** `scripts/toolkit/storage.py` (`StorageGuard`), `scripts/toolkit/media_server_checks.py`, `scripts/toolkit/sync_cards.py`.
- **Acceptance tests:**
  - Simulated missing `.mount_ok` or device-ID change suppresses refresh triggers completely.
  - Emits exactly one deduplicated warning card per outage window.
  - Refresh resumes only after storage checks succeed for `N` consecutive stabilization cycles.

### #8 — Reproducible Synthetic Screenshots / Browser E2E & ARM64 CI Matrix *(Milestone 7)*
- **Status:** **Implemented** (`scripts/verify_ci_arch.sh` + native `ubuntu-24.04` / `ubuntu-24.04-arm` matrices across `ci.yml`, `e2e-clean-host.yml`, `e2e-live-api.yml`, `e2e-optional-profiles.yml` + `tests/visual_browser_e2e.py` / `.github/workflows/e2e-visual-browser.yml` with pinned `playwright==1.66.1`, `1280×800` & `390×844`, `EN`/`DE`, read-only & `--enable-apply`, 14-day screenshot artifacts)
- **Honest scope:** Zero QEMU emulation; all 21 pinned images verified for both `linux/amd64` and `linux/arm64` manifests (`cloudflared` and `tailscale` verified via manifest check only — token-gated runtime). Hardware GPU overlays, thermal sensors, rootless Docker full support, external Caddy ACME TLS, and live Discord webhook API delivery (local transport mock tested only in BP88) remain outside CI.
- **Value:** Replaces manual screenshot capture with an isolated synthetic-data browser job (token never shown in images) and verifies tests and Compose config natively on `arm64`/`aarch64`.
- **Effort:** Small–Medium
- **Dependencies:** None (placed in a separate/optional workflow to keep fast PR CI lean).
- **Reusable modules:** `README.md`, `README.de.md`, `scripts/run_tests.sh`, `.github/workflows/`.
- **Acceptance tests:**
  - Automated browser E2E exercises login, EN/DE toggle, wizard validation, plan preview, and JSON export against synthetic fixtures with zero CSP/console errors.
  - Generated PNG previews are secret-free and contain zero auth tokens or real host paths.
  - ARM64 CI matrix executes `./scripts/run_tests.sh` and `docker compose config --quiet` cleanly.

## Quality & Reliability Tasks

| Task | Status | Scope | Acceptance Criteria |
| :--- | :--- | :--- | :--- |
| **Stabilize Jellyfin 12 BoxSet timing test** | **Implemented** | Settled `Scan Media Library` / `Collection*` tasks via `GET /ScheduledTasks` before `BoxSet` create/delete in `tests/live_e2e_harness.py` (PR #24) with extra non-secret failure diagnostics | Root cause documented and fixed cleanly without weakening deletion/preservation assertions |
| **End-to-end installer E2E workflow** | **Implemented** | `e2e-installer` job in `.github/workflows/e2e-clean-host.yml` running `tests/installer_clean_host_e2e.sh` natively on `ubuntu-24.04` (`amd64`) & `ubuntu-24.04-arm` (`arm64`) | Covers `--plan` (0 writes), refusal gates (`--apply` w/o `--yes`, `--start-stack` w/o `--apply`, default `--separate-device`), plain `--apply --yes` (`0600` `.env`/state/recovery, no auto-start), explicit Jellyfin-only `--start-stack` + health/HTTP/`--doctor`, idempotent re-run preserving synthetic secret, interrupted apply/`--resume`, modular `media-management,usenet,automation` + `integrity-hooks` with synthetic keys & clean teardown |

## Deliberate Non-Goals (Out of Scope)

- **No privileged all-in-one monolith:** Containers stay isolated with least-privilege defaults (no `SYS_ADMIN`, no `apparmor: unconfined`, no unauthenticated `0.0.0.0` control API).
- **No preconfigured public trackers, indexers, or Usenet providers:** Users configure only their own lawfully authorized sources locally.
- **No `:latest` image tags or blind auto-updates:** Reproducible pinned versions/digests remain mandatory.
- **No raw Docker socket exposed inside the Web Control Panel.**
- **No heavy orchestration rewrite or unmaintained third-party daemon dependency** (pure Python stdlib + Docker Compose remains the maintainability foundation).
- **No foreign code copying:** All roadmap implementations are written cleanly in-repo under MIT licensing.
