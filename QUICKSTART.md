# Quick Start Guide (Wizard & Manual)

> [!WARNING]
> **Public Beta (`v0.4.0-beta.2` — Pre-release):** On current `main`, **404/404** isolated automated tests (0 skips on native **`linux/amd64` & `linux/arm64`** CI), Compose validation (base + 13 profiles / 20 services + 5 overlays), ShellCheck, CodeQL, hardened `media-sync` container builds (stdlib, `INSTALL_FFMPEG=true`, `INSTALL_BANNERS=true`), `web-panel-apply-e2e`, real isolated container `update-stack-e2e`, Single-Tier + Two-Tier + CLI Installer (`e2e-installer`) Clean-Host E2E, optional profiles E2E (`recyclarr:9.1.0` CLI smoke), visual browser E2E, and live local API E2E pass. See [FEATURES.md](FEATURES.md), [SERVICE_SETUP.md](SERVICE_SETUP.md), and [CHANGELOG.md](CHANGELOG.md) for full details and honest limits. **Three distinct retention modes (all default OFF):** `auto_retention` (immediate irreversible disk reclamation via `*arr` API, no extra quarantine wait), `season_quarantine` (reversible same-device move; disk NOT freed until manual hash-gated purge), and `deletion_sync` (`deleteFiles=false`, metadata/request-only `recovery_log`). Test first in an isolated environment using synthetic media, keep dry-run defaults enabled, and keep all real secrets strictly local.

No AI assistant is required. Use either the guided setup wizard or the manual steps below.

## 1. Prerequisites

- Linux host with Docker Engine and Docker Compose plugin (`docker compose version`)
- `python3` (3.11+ recommended; tested with Python 3.12.3)
- `bash`, `sh`, `gzip`, GNU `tar`
- Optional for `scripts/media_audit.py --probe`: `ffprobe` (from `ffmpeg`)
- Optional for off-site backups: `rclone` (ideally with an encrypted `crypt` remote)

> [!NOTE]
> Verified natively in CI on **Linux `amd64` (`ubuntu-24.04`) and `arm64` (`ubuntu-24.04-arm`)** (0 skips). On macOS, Windows, or Podman, confirm image behavior, GNU `tar` options, and bind mounts locally before relying on them.

## 2. Option A: Guided Linux Installer (Recommended)

`scripts/install.py` walks through host prerequisites, storage paths, mount separation, resource tier, all 13 optional Compose profiles, all 5 overlays (including GPU and optional EBML integrity hooks), and every opt-in environment feature with clear English explanations of purpose, prerequisites, impact, risk level, and safe defaults. It uses the versioned schema in `scripts/toolkit/installer_schema.json` (`1.1.0`, backwards-compatible with `1.0.0` configs) and pure logic in `scripts/toolkit/installer_core.py` (reusing `setup_wizard.py`, `sync_config.py`, and `setup_host.sh`), shared directly with `scripts/web_panel.py`. The 21 expert `<SVC>_OOM_SCORE_ADJ` knobs stay at neutral default `0` in `.env.example` / Compose (`EXPERT_COMPOSE_ONLY_ALLOWLIST`).

```bash
# Guided interactive walkthrough (defaults to dry-run; --lang de for German; type 'q' at any prompt to abort)
python3 scripts/install.py
python3 scripts/install.py --lang de

# Browse every real option, prerequisite, impact, and default
python3 scripts/install.py --list-options

# Non-interactive prerequisite probe, read-only diagnostics, validation, and JSON plan (zero changes)
python3 scripts/install.py --check-prereqs --json
python3 scripts/install.py --doctor
python3 scripts/install.py --profiles media-management,usenet,automation --overlays integrity-hooks --plan --json

# Resume from previous non-secret state or apply explicitly (creates 0600 files; never asks for secrets or starts containers)
python3 scripts/install.py --resume --profiles media-management,usenet --prepare-dirs --apply --yes

# Separate opt-in to start ONLY the selected stack after apply and readiness checks pass (default is NO):
python3 scripts/install.py --resume --profiles media-management,usenet --apply --yes --allow-overwrite --start-stack
```

Safety notes:
- Existing `.env` files are never overwritten unless you explicitly confirm / pass `--allow-overwrite` (which creates a `0600` `.env.bak.<timestamp>` backup and preserves existing local secret lines verbatim).
- Destructive or security-sensitive options require explicit confirmation (`CONFIRM` interactively or `--confirm-risky` non-interactively).
- The installer never calls `sudo`, never opens firewall ports, never fetches remote scripts, and never starts containers automatically.

The concise `scripts/setup_wizard.py` helper remains available and unchanged:

```bash
python3 scripts/setup_wizard.py
python3 scripts/setup_wizard.py --write-env
```

## 3. Option B: Manual Configuration

```bash
cp .env.example .env
chmod 600 .env
id -u && id -g
```

Edit `.env` locally to set `PUID`, `PGID`, `TIMEZONE`, storage paths (`CONFIG_DIR`, `DATA_ROOT`, `MEDIA_DIR`, `TRANSCODE_DIR`, `BACKUP_DIR`), and resource limits. Leave secrets empty until you enable a profile that uses them.

## 4. Storage Layout & Mount Guard

By default (`MOUNT_GUARD_ENABLED=true`, `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true`), media containers refuse to start if `MEDIA_DIR` is missing its canary or resides on the root filesystem.

- **Dedicated media drive (recommended):**
  1. Mount your drive permanently via UUID (`sudo blkid`) in `/etc/fstab` at `MEDIA_DIR`.
  2. Prepare directories and place `.mount_ok` on the **mounted** drive:
     ```bash
     ./scripts/setup_host.sh --dry-run
     ./scripts/setup_host.sh --apply --create-canary
     touch "<YOUR_MEDIA_DIR>/.mount_ok"
     ```
  3. Verify distinct device IDs:
     ```bash
     stat -c '%d %n' "<YOUR_DATA_ROOT>" "<YOUR_MEDIA_DIR>"
     ```
- **Single-disk / local testing only:**
  Set `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false` in `.env`, run `./scripts/setup_host.sh --apply --create-canary`, and `touch "<YOUR_MEDIA_DIR>/.mount_ok"`.

## 5. Validate & Start the Core Stack

```bash
./scripts/run_tests.sh
docker compose config >/dev/null
docker compose up -d
docker compose ps
```

Open `http://127.0.0.1:8096` locally (or forward via SSH: `ssh -L 8096:127.0.0.1:8096 <host>`) and complete Jellyfin setup.

For post-start service wiring (internal URLs, API-key locations, Single-Tier vs. Two-Tier storage paths, reverse-proxy/LAN access, backup→restore smoke test, and upgrade/rollback), continue with [FIRST_RUN.md](FIRST_RUN.md).

## 6. Enable Optional Modular Profiles

All profiles are disabled by default and bind strictly to `127.0.0.1`:

| Profile | Services & Default Loopback Ports | Local Configuration Notes |
| :--- | :--- | :--- |
| `media-management` | `radarr` (`7878`), `sonarr` (`8989`), `bazarr` (`6767`) | Empty configs; configure library paths pointing to `/data/media` |
| `usenet` | `sabnzbd` (`8080`), `prowlarr` (`9696`) | Authorized Usenet content only; add your own provider/indexers locally |
| `requests` | `seerr` (`5055`) | Unpatched upstream image; connect locally after Jellyfin setup |
| `retention` | `maintainerr` (`6246`) | Media mounted `:ro,rslave`; define your own rules in UI |
| `quality-profiles` | `recyclarr` (v9 server, no host port) | Writable `${CONFIG_DIR}/recyclarr`, `RECYCLARR_API_KEY` (>=32 chars), default `RECYCLARR_MEM_LIMIT=384m`; generate TRaSH references via `scripts/recyclarr_presets.py`, run `exec recyclarr recyclarr sync --preview`, restart after YAML edits |
| `automation` | `media-sync` (no port) | Set internal URLs (e.g. `http://jellyfin:8096`) and keys in `.env`; stays **dry-run** unless **both** `MEDIA_SYNC_DRY_RUN=false` and `--apply` (via Compose override) are set (see [FIRST_RUN.md](FIRST_RUN.md)); rebuild after updates (`build media-sync`) |
| `monitoring` | `socket-proxy` (internal only), `beszel` (`8090`), `beszel-agent`, `dozzle` (`8888`) | Set `DOCKER_GID` and `BESZEL_AGENT_KEY`/`TOKEN` locally (no host port `2375`) |
| `updates` | `socket-proxy`, `diun` | Notification-only update collector (no auto-updates) |
| `autoheal` | `autoheal` | Opt-in label `autoheal=true`; non-root `65534:${DOCKER_GID}`; mounts Docker socket RW (see [SECURITY.md](SECURITY.md)) |
| `remote-cloudflare` | `cloudflared` | Outbound tunnel; requires `CLOUDFLARE_TUNNEL_TOKEN` |
| `remote-tailscale` | `tailscale` | Userspace mode; authenticate locally |
| `tools` | `code-server` (`8443`) | Set strong `CODE_SERVER_PASSWORD`; workspace mounted `:ro` |

Preview `media-sync` without running any containers:
```bash
python3 scripts/media_sync.py --mock-demo
python3 scripts/media_sync.py --config-check
```

## 7. Optional GPU Transcoding Overlays

```bash
getent group video render   # Confirm VIDEO_GID / RENDER_GID locally
docker compose -f docker-compose.yml -f compose/gpu-intel.yml up -d
# Or: compose/gpu-vaapi-generic.yml | compose/gpu-nvidia.yml (untested)
```

## 8. Optional Host Templates & `ffprobe` Cap

- Files under `host/` are **never** installed automatically. Remove `.example`, replace every `<PLACEHOLDER>`, review comments, and opt in explicitly via `scripts/setup_host.sh --apply --install-...`.
- Optional low-RAM `ffprobe` wrapper: `templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example`.

## 9. Official Upstream Documentation

Configure every optional third-party service using its official docs (no vendor configs or unlicensed assets are bundled):
- Jellyfin: https://jellyfin.org/docs/
- Sonarr: https://wiki.servarr.com/sonarr
- Radarr: https://wiki.servarr.com/radarr
- Bazarr: https://wiki.bazarr.media/
- SABnzbd: https://sabnzbd.org/wiki/
- Prowlarr: https://wiki.servarr.com/prowlarr
- Seerr: https://docs.seerr.dev/
- Maintainerr: https://docs.maintainerr.info/
- Recyclarr & TRaSH Guides: https://recyclarr.dev/ and https://trash-guides.info/
- Beszel: https://beszel.dev/
- Dozzle: https://dozzle.dev/
- Diun: https://crazymax.dev/diun/
