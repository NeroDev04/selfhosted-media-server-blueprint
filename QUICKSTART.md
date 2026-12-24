# Quick Start Guide (Wizard & Manual)

> [!WARNING]
> **Public Beta (`v0.2.0-beta.8`):** 87 automated tests (incl. SABnzbd 5.x `set_config` regression), Compose validation (13 profiles / 20 services), ShellCheck, hardened `media-sync` container builds, Single-Tier + Two-Tier E2E, optional profiles E2E (`recyclarr` CLI smoke), and live local API E2E (`bootstrap_stack.py`, Jellyfin 12 `access_sync` + branding + live `BoxSet` removal preserving synthetic Movie & `.mp4`, SABnzbd 5.2.0 `speedlimit` + `misc` tuning apply/restore + `pause`/`resume` + `queue_control` dry-run, Radarr `qualityprofile` + `manualimport` + `unfound_movies` reads, hybrid real-fs season quarantine/restore, and Recyclarr v9.1.0 `sync --preview` `exit 0`) pass in CI. **Live Discord webhooks, external tunnels/hub keys (`remote-*`, `beszel-agent`), `arm64`, GPU passthrough, live `*arr`/Seerr/Maintainerr/orphan-import mutations, full live Sonarr episode-file quarantine, and real providers/downloads remain untested or excluded (see [ARCHITECTURE.md](ARCHITECTURE.md)). `recovery_log` is metadata/request recovery only (`deletion_sync` uses `deleteFiles=false`); `sync_season_quarantine.py` / `scripts/season_quarantine.py` provides opt-in reversible same-device file quarantine & restore with a separate manual hash-gated purge.** Test first in an isolated environment using synthetic media, keep dry-run defaults enabled (`MEDIA_SYNC_DRY_RUN=true`, `MEDIA_SYNC_RETENTION_DELETE_ENABLED=false`, `BIND_ADDRESS=127.0.0.1`), and keep all real secrets strictly local (never committed to Git).

No AI assistant is required. Use either the guided setup wizard or the manual steps below.

## 1. Prerequisites

- Linux host with Docker Engine and Docker Compose plugin (`docker compose version`)
- `python3` (3.11+ recommended; tested with Python 3.12.3)
- `bash`, `sh`, `gzip`, GNU `tar`
- Optional for `scripts/media_audit.py --probe`: `ffprobe` (from `ffmpeg`)
- Optional for off-site backups: `rclone` (ideally with an encrypted `crypt` remote)

> [!NOTE]
> Verified on Linux `x86_64`. On ARM64, macOS, or Windows, confirm image behavior, GNU `tar` options, and bind mounts locally before relying on them.

## 2. Option A: Guided Setup Wizard (Recommended)

The wizard inspects your OS, CPU/RAM (selecting `compact`, `balanced`, or `performance` limits via `--tier auto`), free disk space, real `DATA_ROOT` vs. `MEDIA_DIR` filesystem device IDs, UID/GID, Docker socket GID, `video`/`render` GIDs, `/dev/dri`, and NVIDIA device nodes, then previews a safe `.env` with **all secrets left empty**:

```bash
# Dry-run preview (makes zero changes)
python3 scripts/setup_wizard.py

# Write .env (mode 0600) after interactive confirmation
python3 scripts/setup_wizard.py --write-env
```

Non-interactive example (still dry-run unless `--write-env` is added):
```bash
python3 scripts/setup_wizard.py \
  --non-interactive \
  --profiles media-management,usenet,automation,monitoring \
  --gpu none \
  --timezone UTC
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
| `quality-profiles` | `recyclarr` (one-shot) | Empty config dir; place your own `recyclarr.yml` before running `run --rm recyclarr sync` |
| `automation` | `media-sync` (no port) | Set internal URLs (e.g. `http://jellyfin:8096`) and keys in `.env`; stays **dry-run** unless explicitly overridden |
| `monitoring` | `socket-proxy` (`2375`), `beszel` (`8090`), `beszel-agent`, `dozzle` (`8888`) | Set `DOCKER_GID` and `BESZEL_AGENT_KEY` locally |
| `updates` | `socket-proxy`, `diun` | Notification-only update collector (no auto-updates) |
| `autoheal` | `autoheal` | Opt-in label `autoheal=true`; mounts Docker socket RW (see [SECURITY.md](SECURITY.md)) |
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
