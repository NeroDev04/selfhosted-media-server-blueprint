# Self-Hosted Media Server Blueprint

Hardware-independent, secure-by-default Docker Compose and operations template for running your own media server **exclusively for your own or lawfully obtained media**.

> [!IMPORTANT]
> This repository is a **sanitized blueprint with no production credentials, no real media titles, no indexer/acquisition configurations, and no private host topology**. All examples and test fixtures are synthetic.

## What Is This Template For?

- Self-hosted streaming of your own videos, recordings, series, or home movies via **Jellyfin**.
- Fail-closed safeguards (mount canary, separate-device checks, `--dry-run` defaults, no automatic deletions or updates).
- Generic, reusable operations and maintenance scripts (SQLite-consistent backup/restore, health checks, read-only media audit, read-only update report, opt-in host helper).
- Optional, strictly disabled Compose profiles for monitoring, update notifications, autoheal, remote access, and a web editor.

## Secure Defaults (Out of the Box)

- **Loopback only:** All web UIs (including Jellyfin) bind exclusively to `127.0.0.1` by default (`BIND_ADDRESS=127.0.0.1`). No external ports are exposed without explicit configuration.
- **No default passwords:** Every secret variable in [`.env.example`](.env.example) is empty. Optional services that require passwords or tokens (`code-server`, `cloudflared`, `beszel-agent`) refuse to work without local configuration.
- **No automatic media deletion:** No automated deletion logic is included; `scripts/media_audit.py` is strictly read-only.
- **No automatic container updates, host updates, or reboots:** Maintenance, setup, and Docker scripts default to **dry-run** and require explicit local opt-in (`--apply` and policy flags).
- **No GPU or hardware lock-in:** Hardware transcoding, CPU/RAM limits, paths, UID/GID, timezone, and optional Linux tuning templates are all configurable.
- **No AI requirement:** Setup works completely manually ([QUICKSTART.md](QUICKSTART.md)); an optional privacy-conscious AI prompt is also provided ([AI_SETUP.md](AI_SETUP.md)).

## Architecture at a Glance

| Component | Default | Purpose |
| :--- | :--- | :--- |
| `jellyfin` | enabled (`127.0.0.1:8096` only) | Media server for own/lawfully obtained media |
| `compose/gpu-*.yml` | optional (overlay) | Intel VA-API/QSV, generic VA-API, or NVIDIA (untested template) |
| `compose/thermal-linux-example.yml` | optional (overlay) | Linux `cpufreq`/`hwmon` thermal limiter (dry-run default) |
| Profile `monitoring` | disabled | `socket-proxy` (GET-only), `beszel`, `beszel-agent`, `dozzle` |
| Profile `updates` | disabled | `socket-proxy` + `diun` (notification collector only, no auto-updates) |
| Profile `autoheal` | disabled | Label-based opt-in restart (`autoheal=true`; mounts Docker socket RW!) |
| Profile `remote-cloudflare` | disabled | Outbound Cloudflare Tunnel (requires token) |
| Profile `remote-tailscale` | disabled | Tailscale in userspace mode (no preconfigured tailnet values) |
| Profile `tools` | disabled | `code-server` (loopback only, mandatory password) |

## Quick Start (Manual)

```bash
cp .env.example .env && chmod 600 .env
./scripts/setup_host.sh --dry-run
# Then customize .env locally (paths, PUID/PGID, TIMEZONE, optional limits)
./scripts/run_tests.sh
docker compose config >/dev/null
docker compose up -d
```

Full step-by-step instructions (including external storage and mount canary): [QUICKSTART.md](QUICKSTART.md).

## Documentation

| File | Contents |
| :--- | :--- |
| [QUICKSTART.md](QUICKSTART.md) | Manual installation without AI, mount guard, optional overlays and profiles |
| [AI_SETUP.md](AI_SETUP.md) | Optional copy-paste prompt for AI-assisted setup with strict privacy rules |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Modular Compose architecture, directory layout, compatibility status |
| [SECURITY.md](SECURITY.md) | Security model, loopback default, Docker socket risks, secret hygiene |
| [BACKUP_RESTORE.md](BACKUP_RESTORE.md) | Consistent SQLite backup/restore, tar-slip protection, optional encrypted off-site backup |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | Notes on referenced (not bundled) third-party container images and tools |
| [LICENSE](LICENSE) | MIT License (`Copyright (c) 2026 NeroDev04`) |

## Common Operations Commands

```bash
# Isolated tests, syntax checks, and Compose validation
./scripts/run_tests.sh

# Read-only health check (mount canary, RAM/disk, optional Jellyfin)
python3 scripts/healthcheck.py --data-dir ./runtime/data --media-dir ./runtime/media --jellyfin-url http://127.0.0.1:8096

# Read-only media audit (never deletes or moves files)
python3 scripts/media_audit.py /path/to/your-media --type movie --probe

# Backup (dry-run first!)
./scripts/backup_configs.sh --dry-run
./scripts/backup_configs.sh

# Restore preview (validates archive safety + SQLite quick_check)
./scripts/restore_from_backup.sh --dry-run /path/to/backup.tar.gz

# Docker maintenance (defaults to dry-run; pruning requires --apply + opt-in flags)
./scripts/docker_maintenance.sh --dry-run

# Read-only update report (never modifies containers)
python3 scripts/container_update_report.py --dry-run
```

## Known Limitations & Verified Platforms

- **Verified test environment:** Linux `x86_64`, Python `3.12.3`, GNU Bash `5.2.21`, Docker Compose `v2.40.3`.
- **Not verified at runtime:** `arm64`/`aarch64` container execution, macOS/Windows hosts, Podman, hardware transcoding (`gpu-intel.yml`, `gpu-vaapi-generic.yml`, `gpu-nvidia.yml`), `cpu_thermal_limit.py` on real hardware, live image pulls, and `host_maintenance.py --apply` against live `apt`.
- `scripts/backup_configs.sh` uses GNU `tar` options (`--transform`, `--warning=no-file-changed`).
- `templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example` modifies a binary inside the `linuxserver/jellyfin` container and must be re-tested after every image update.
