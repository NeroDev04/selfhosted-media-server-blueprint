# Manual Quick Start (No AI Required)

This guide walks through the full installation without using any AI tools.

## 1. Prerequisites

- Linux host with Docker Engine and the Docker Compose plugin (`docker compose version`)
- `python3` (3.11+ recommended; tested with Python 3.12.3)
- `bash`, `sh`, `gzip`, GNU `tar`
- Optional for `scripts/media_audit.py --probe`: `ffprobe` (from `ffmpeg`)
- Optional for off-site backups: `rclone` (with a locally configured, ideally encrypted `crypt` remote)

> [!NOTE]
> These scripts were tested on Linux `x86_64`. On ARM64, macOS, or Windows, verify image compatibility, GNU `tar` options, and bind mounts locally before relying on them.

## 2. Create Local Configuration

1. Clone or unpack this repository locally.
2. Copy the example environment file and restrict its permissions:
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```
3. Check your user and group IDs:
   ```bash
   id -u
   id -g
   ```
   Set those values in `.env` as `PUID` and `PGID`.
4. Set `TIMEZONE` in `.env` to a valid IANA timezone (for example `UTC`).
5. Adjust directories and resource limits to match your hardware:
   - `CONFIG_DIR`, `DATA_ROOT`, `MEDIA_DIR`, `TRANSCODE_DIR`, `BACKUP_DIR`, and optional `MIRROR_DIR`
   - `JELLYFIN_MEM_LIMIT`, `JELLYFIN_MEM_RESERVATION`, `JELLYFIN_CPUS`

## 3. Prepare Directories & Mount Guard

By default (`MOUNT_GUARD_ENABLED=true`, `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true`), the mount guard prevents Jellyfin from starting against an empty directory if an external media drive is not mounted.

- **Option A: Dedicated media drive (recommended)**
  1. Add your drive by UUID (`sudo blkid`) in `/etc/fstab` at your chosen `MEDIA_DIR` (for example `/srv/media`) and mount it.
  2. Create directories and place the canary file on the **mounted** drive:
     ```bash
     ./scripts/setup_host.sh --dry-run
     ./scripts/setup_host.sh --apply --create-canary
     touch "<YOUR_MEDIA_DIR>/.mount_ok"
     ```
  3. Confirm that `DATA_ROOT` and `MEDIA_DIR` have distinct device IDs:
     ```bash
     stat -c '%d %n' "<YOUR_DATA_ROOT>" "<YOUR_MEDIA_DIR>"
     ```

- **Option B: Single disk / local testing**
  Only if you deliberately do not use a separate media drive:
  - Set `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false` in `.env`
  - Create directories and canary files locally:
    ```bash
    ./scripts/setup_host.sh --apply --create-canary
    touch "<YOUR_MEDIA_DIR>/.mount_ok"
    ```

## 4. Validate Configuration & Start the Core Stack

```bash
# 1. Run isolated template tests
./scripts/run_tests.sh

# 2. Validate Compose syntax
docker compose config >/dev/null

# 3. Start the core service (Jellyfin on 127.0.0.1:8096 only)
docker compose up -d
docker compose ps
```

Open `http://127.0.0.1:8096` locally (or via SSH port forwarding: `ssh -L 8096:127.0.0.1:8096 <host>`) and complete the Jellyfin setup wizard.

> [!CAUTION]
> Only change `BIND_ADDRESS` when access is protected by your own reverse proxy with TLS/authentication or by a private VPN.

## 5. Optional GPU Transcoding Overlays

Without an overlay, Jellyfin uses software transcoding (the hardware-independent default).

```bash
# Check local group IDs:
getent group video render

# Optionally set VIDEO_GID, RENDER_GID, DRI_DEVICE_PATH, and LIBVA_DRIVER_NAME in .env:
docker compose -f docker-compose.yml -f compose/gpu-intel.yml up -d
# Or generic VA-API:
docker compose -f docker-compose.yml -f compose/gpu-vaapi-generic.yml up -d
# Or NVIDIA example (requires host drivers + NVIDIA Container Toolkit; untested here):
docker compose -f docker-compose.yml -f compose/gpu-nvidia.yml up -d
```

## 6. Optional Compose Profiles

All profiles are disabled by default. Configure required values/secrets locally in `.env` first:

- **Monitoring (`socket-proxy`, `beszel`, `beszel-agent`, `dozzle`):**
  1. Set `DOCKER_GID` (`stat -c '%g' /var/run/docker.sock`).
  2. Enter `BESZEL_AGENT_KEY` locally (generated after starting `beszel` on `127.0.0.1:8090`).
  3. Run `docker compose --profile monitoring up -d`.
- **Update notifications (`diun`, no auto-updates):**
  Set `DOCKER_GID` and run `docker compose --profile updates up -d`.
- **Opt-in autoheal (mounts Docker socket RW! Read [SECURITY.md](SECURITY.md) first):**
  Run `docker compose --profile autoheal up -d`.
- **Remote access (Cloudflare Tunnel / Tailscale):**
  Only enable after a deliberate security review using your own account/token (`--profile remote-cloudflare` or `--profile remote-tailscale`).
- **On-demand web editor (`code-server`):**
  Set a strong `CODE_SERVER_PASSWORD` in `.env` (`127.0.0.1:8443`), then run `docker compose --profile tools up -d`.

## 7. Optional Host Templates (`host/`)

Files under `host/` are **never** installed or enabled automatically:
- `host/sysctl/99-mediaserver.conf.example`
- `host/udev/70-usb-hdd-no-autosuspend.rules.example`
- `host/modprobe/disable-powerclamp.conf.example`
- `host/systemd/*.example`
- `host/crontab.example`

Copy each file (removing `.example`), replace every `<PLACEHOLDER>`, review all commented lines carefully, and then install manually or opt in via `scripts/setup_host.sh --apply --install-...`.

## 8. Optional `ffprobe` Memory Cap

For low-RAM hosts, `templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example` provides an optional wrapper for `linuxserver/jellyfin`. Copy it to `<CONFIG_DIR>/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh`, make it executable, and mount it read-only only if needed.
