# Self-Hosted Media Server Blueprint

English | [Deutsch](README.de.md)

[![CI](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/ci.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/ci.yml)
[![Clean-Host E2E](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-clean-host.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-clean-host.yml)
[![Live API E2E](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-live-api.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-live-api.yml)
[![Optional Profiles E2E](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-optional-profiles.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-optional-profiles.yml)
[![Visual Browser E2E](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-visual-browser.yml/badge.svg)](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-visual-browser.yml)

**Current pre-release:** [`v0.4.0-beta.2`](CHANGELOG.md) (Public Beta — [All Releases](https://github.com/NeroDev04/selfhosted-media-server-blueprint/releases))

**Modular, secure-by-default Docker Compose blueprint for a self-hosted media server — with a guided DE/EN installer, a loopback-only Web Control Panel, and opt-in automation.**

Start with a minimal Jellyfin core on `127.0.0.1:8096`, then enable only the profiles, overlays, and safety-gated operations you actually want.

> [!IMPORTANT]
> **Lawfully obtained/authorized media only.** This repository contains **zero credentials, zero preconfigured providers or indexers, zero real media titles, zero copyrighted downloads, and zero private host topology**. All optional features start disabled and dry-run by default; all examples and test fixtures are synthetic.

## Why This Blueprint?

- **Minimal core, modular opt-in:** `docker compose up -d` starts only Jellyfin (read-only media). 13 optional profiles (20 services) and 5 overlays stay off until enabled.
- **One shared configuration engine:** The CLI installer (`scripts/install.py`), the local Web Control Panel (`scripts/web_panel.py`), and JSON exports all use the same versioned `installer_schema.json` (`1.1.0`, backwards-compatible with `1.0.0`), `installer_core.py`, DE/EN catalogs, and static parity check (`tests/test_wp4_parity.py`).
- **Fail-closed safety by default:** Loopback-only ports (`127.0.0.1`), empty `.env.example` secrets, mount canary guards, dry-run previews, and explicit confirmation gates before any destructive action.
- **Zero third-party Python dependencies:** Every script, daemon, installer, and web panel runs on pure Python `3.10+` stdlib and POSIX/GNU shell tools.
- **Honest verification:** Automated CI runs **404/404** isolated unit/integration tests on **native `linux/amd64` and `linux/arm64` runners (0 skips in CI)**, Compose validation, ShellCheck, container builds, real isolated container update E2E, and live local API E2E checks. Full matrix & limits: [FEATURES.md](FEATURES.md).

## Quickstart

### Option A — Guided CLI Installer (Dry-Run Default)

```bash
# Interactive setup (English default; pass --lang de for German)
python3 scripts/install.py
python3 scripts/install.py --lang de

# Non-interactive preview, read-only diagnostics & schema inspection
python3 scripts/install.py --list-options
python3 scripts/install.py --plan --json
python3 scripts/install.py --doctor
```

Apply only after reviewing the plan (`--apply` creates `0600` `.env` & state files while preserving existing local secrets). Container startup is a separate default-NO opt-in (`--start-stack`).

### Option B — Local Web Control Panel (Plan-Only Default; Opt-In `--enable-apply`)

```bash
# Default: strictly read-only / plan-only at http://127.0.0.1:8787 (one-time token printed to stderr)
python3 scripts/web_panel.py

# Optional: explicitly authorize local apply & separate readiness-gated stack start (loopback only)
python3 scripts/web_panel.py --enable-apply
```

Check real host/Docker prerequisites, pick profiles/overlays/options in EN or DE, preview the live validated Compose command, and export a secret-free `installer-config.json` to reuse locally with:

```bash
python3 scripts/install.py --config-file installer-config.json --plan
python3 scripts/install.py --config-file installer-config.json --apply
```

### Option C — Manual Minimal Core

```bash
./scripts/run_tests.sh
./scripts/setup_host.sh --dry-run
docker compose config >/dev/null
docker compose up -d
```

See [QUICKSTART.md](QUICKSTART.md) for mount-canary setup and [FIRST_RUN.md](FIRST_RUN.md) for service wiring (`bootstrap_stack.py`), **Jellyfin real-time library monitoring** (`EnableRealtimeMonitor=true` for local drives plus one-time `MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN=true` after the first real import into an empty library; manual scan/12h fallback for `media-sync` off or NFS/SMB; read-only status in `install.py --doctor` & bootstrap preview), storage layout, reverse-proxy setup, and upgrades.

## Prerequisites & Security Boundaries

| Area | Requirement / Guarantee |
| :--- | :--- |
| **Host** | Linux **`amd64` (`ubuntu-24.04`) & `arm64` (`ubuntu-24.04-arm`) natively verified in CI** (0 skips; macOS / Windows / Podman not CI-verified); Python `3.10+`, GNU Bash, Docker Engine + Compose v2; **standard rootful Docker recommended** (rootless `PUID > 0` has reproducible subuid/`EACCES` bind-mount limits — see [FIRST_RUN.md](FIRST_RUN.md#9-rootless-docker-notes--upstream-log-hygiene)); fixed container/network names prevent parallel stacks on the same daemon (fail-closed collision check) |
| **Web Panel** | **Read-only / plan-only & bootstrap-preview-only by default** (`404` on mutating routes). Optional CLI-only `--enable-apply` enables nonce- & `plan_sha256`-gated local apply (`0600`), separate stack start, and opt-in `bootstrap_stack.py` v2 API-linking apply (in-memory key discovery only, `.env` untouched, 0 indexers, optional `bazarr_link` / `--bazarr-link` with 0 providers, Seerr/Maintainerr guided) — still zero stop/down/prune/update/shell/Docker-socket routes; loopback `127.0.0.1` / `::1` only; zero CORS; token + `HttpOnly; SameSite=Strict` + CSRF + strict `Host`/`Origin`/CSP (no CDNs) |
| **Secrets** | Entered manually in local `.env` (never prompted, stored, or logged by installer or Web Panel); `.env` excluded from backups by default |
| **Storage Safety** | Media mounted `:ro,rslave` in Jellyfin/Maintainerr/`media-sync`; fails closed if `.mount_ok` canary is missing (or on root device when enabled) |
| **Destructive Actions** | Storage retention, pruning, deletion sync, and auto-updates default **OFF / dry-run**; see the three distinct storage modes in [FEATURES.md](FEATURES.md#three-distinct-storage-modes-all-default-off--dry-run) |
| **External Sources** | Zero preconfigured Usenet providers, indexers, quality YAMLs, or third-party themes — bring your own authorized setup |

## Architecture Overview

```mermaid
flowchart LR
  subgraph Setup["Shared Setup Layer (No Secrets)"]
    CLI["scripts/install.py\n(DE / EN CLI)"]
    WEB["scripts/web_panel.py\n(127.0.0.1 Plan / --enable-apply)"]
    CORE["installer_schema.json\ninstaller_core.py + i18n"]
    CLI --> CORE
    WEB --> CORE
  end

  CORE -->|"dry-run plan / 0600 .env"| GUARD["Storage & Mount Guard\n(.mount_ok + device check)"]

  subgraph Stack["Docker Compose Stack (Loopback 127.0.0.1)"]
    CORE_SVC["Core: Jellyfin :8096\n(media :ro,rslave)"]
    ARR["Opt-in: media-management\nRadarr · Sonarr · Bazarr"]
    USENET["Opt-in: usenet\nSABnzbd · Prowlarr"]
    EXTRA["Opt-in: requests · retention\nquality-profiles · proxy"]
    OPS["Opt-in: automation (dry-run)\nmonitoring · updates · autoheal"]
  end

  GUARD --> CORE_SVC
  GUARD --> ARR
  ARR <--> USENET
  EXTRA -.-> CORE_SVC
  OPS -.-> CORE_SVC
  OPS -.-> ARR
```

Full module layout and source-level parity inventory: [ARCHITECTURE.md](ARCHITECTURE.md).

## Previews & Screenshots

> [!NOTE]
> **Screenshot status (honest disclosure):** Web Control Panel PNG screenshots (`EN`/`DE`, `1280×800` & `390×844`, read-only & `--enable-apply`) are generated deterministically on **both native `amd64` and `arm64`** runners as 14-day CI artifacts by **[Visual Browser E2E](https://github.com/NeroDev04/selfhosted-media-server-blueprint/actions/workflows/e2e-visual-browser.yml)** (`tests/visual_browser_e2e.py`, pinned `playwright==1.66.1`, zero external requests, zero secrets). Below is a synthetic **composite cinema-hero banner** preview rendered from the **real** Python renderer (`scripts/toolkit/sync_banners.py` via `tests/render_banner_previews.py`, 100% original procedural poster/backdrop placeholders, `attachment://hero.png`, `allowed_mentions: {"parse": []}`). Optional pinned `pillow==13.0.0` (`MEDIA_SYNC_INSTALL_BANNERS=true` / `requirements-banners.txt`) is required only for `modern` PNG banners; `classic` and text-only modes remain pure stdlib-only. Full 24-PNG text-embed comparisons remain in the `discord-card-previews` CI artifact.

![Synthetic Discord modern composite cinema-hero banner previews (EN)](docs/previews/discord-cards-en.png)

To inspect or capture authentic, secret-free previews locally using synthetic fixtures:

```bash
# 1. Local Web Control Panel (open http://127.0.0.1:8787 and paste the printed terminal token)
python3 scripts/web_panel.py

# 2. Guided installer dry-run preview (English or German)
python3 scripts/install.py --plan --lang en --profiles media-management,usenet --overlays integrity-hooks

# 3. Synthetic notification / progress card fixture (zero network or filesystem changes)
python3 scripts/media_sync.py --mock-demo

# 4. Deterministic Playwright browser E2E & screenshots (optional dev dependency; runtime stays stdlib-only)
python3 -m pip install -r tests/requirements-visual-e2e.txt
python3 -m playwright install chromium
python3 tests/visual_browser_e2e.py --out-dir ./visual-e2e-artifacts --arch local
```

<details>
<summary>Verified sample output of <code>python3 scripts/media_sync.py --mock-demo</code> (synthetic fixture)</summary>

```json
{
  "mode": "mock-demo",
  "cards": [
    {
      "kind": "progress",
      "severity": "info",
      "title": "Example Documentary (2025)",
      "stage": "Downloading",
      "progress_pct": 64.0,
      "progress_bar": "########----",
      "quality": "1080p / HEVC",
      "lines": [
        "Stage: Downloading",
        "Progress: [########----] 64%",
        "Size: 4.10 GiB",
        "Format: 1080p / HEVC",
        "Synthetic demo item (no real download active)."
      ]
    },
    {
      "kind": "event",
      "event_type": "retention_proposal",
      "severity": "info",
      "title": "Storage threshold dry-run notice",
      "lines": [
        "Stage: 1 (dry-run proposal only)",
        "Protected tags respected: keep, favorite, protected",
        "Deletions executed: 0"
      ]
    }
  ]
}
```

</details>

## Roadmap

1. **Diagnostics & safe recovery (#1 + #7 — Implemented):** Read-only `--doctor` mode (`0` healthy, `1` unhealthy/inconsistent, `2` incomplete, `3` unknown/not_installed) paired with atomic `0600` `install_in_progress` recovery journal, exclusive apply lock, and explicit `--resume`.
2. **Plug-and-play wiring, authorized panel, updates & scan guard (`#2`, `#3`, `#4`, `#5`, `#6` — Implemented):** Optional idempotent `scripts/bootstrap_stack.py` v2 (0 indexers; optional `--bazarr-link` with 0 providers; Seerr/Maintainerr guided), opt-in `--enable-apply` Web Panel apply/start, browser `bootstrap_stack.py` preview/apply, CLI-only `scripts/update_stack.py` (immutable `@sha256`, verified backup, `--no-deps`, DE/EN rollback), and opt-in Storage-outage Scan Guard (`scan_guard.py`, identity pinning, hysteresis, reversible Jellyfin `RefreshLibrary` trigger pause/restore) are live.
3. **Visual QA & multi-arch (#8 — Implemented):** Native `ubuntu-24.04` (`amd64`) & `ubuntu-24.04-arm` (`arm64`) CI/E2E matrices with `scripts/verify_ci_arch.sh` plus Playwright browser E2E & synthetic screenshot artifacts (`tests/visual_browser_e2e.py`). *(Jellyfin 12 `BoxSet` timing test fixed in PR #24.)*

Full priorities, dependencies, reusable modules, non-goals, and acceptance tests: **[ROADMAP.md](ROADMAP.md)** ([Deutsch](ROADMAP.de.md)). *(Standalone `install.py --apply --yes` clean-host E2E runs natively on `amd64`/`arm64` via `e2e-clean-host.yml`.)*

## About

This blueprint grew out of a personal media-server setup evolved over several months and was generalized, expanded, documented, and tested with AI assistance so beginners can use it safely as well. It deliberately excludes private host details, real media or credentials, and exaggerated security promises — start in an isolated test environment with dry-run defaults enabled.

## Documentation

| File | Contents |
| :--- | :--- |
| [CHANGELOG.md](CHANGELOG.md) | Release notes for `v0.4.0-beta.2`, upgrade guide, tested paths & honest limits ([DE](CHANGELOG.de.md)) |
| [FEATURES.md](FEATURES.md) | Full capability matrix, 3 storage modes, common commands, CI status & honest limitations ([DE](FEATURES.de.md)) |
| [ROADMAP.md](ROADMAP.md) | Prioritized development roadmap, dependencies, non-goals & acceptance tests ([DE](ROADMAP.de.md)) |
| [QUICKSTART.md](QUICKSTART.md) | Installer, wizard, manual setup, mount guard, enabling opt-in profiles |
| [FIRST_RUN.md](FIRST_RUN.md) | Service wiring (`bootstrap_stack.py`), double opt-in `media-sync` override, fresh rebuild after updates, Single-/Two-Tier storage, LAN/Caddy proxy, upgrade/rollback |
| [SERVICE_SETUP.md](SERVICE_SETUP.md) | Guided checklists for Bazarr, Seerr, Maintainerr, optional Jellyfin plugins, and hardware-dependent tuning |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Repository layout, `media-sync` safety flow, source-level parity matrix |
| [SECURITY.md](SECURITY.md) | Threat model, loopback/Web Panel guarantees, opt-in risks (`docker.sock`, APIs) |
| [BACKUP_RESTORE.md](BACKUP_RESTORE.md) | Consistent SQLite backup/restore, tar-slip/symlink guards, optional encrypted `rclone` |
| [AI_SETUP.md](AI_SETUP.md) | Optional privacy-safe AI planning prompt (zero secrets) |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | Referenced (not bundled) upstream projects & official docs |
| [LICENSE](LICENSE) | MIT License (`Copyright (c) 2026 NeroDev04`) |
