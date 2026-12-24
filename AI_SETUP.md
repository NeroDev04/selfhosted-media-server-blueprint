# Optional AI-Assisted Setup (`AI_SETUP.md`)

Using an AI assistant is **completely optional**. You can set up the entire blueprint manually using [QUICKSTART.md](QUICKSTART.md).

If you provide this public template repository to an AI assistant as context, it can help tailor local configuration values to your hardware, OS, and desired optional services — **without you sharing sensitive data**.

## Mandatory Privacy & Safety Rules

> [!CAUTION]
> **NEVER upload to an AI or paste into a prompt:**
> - real `.env` files, passwords, API keys, tokens, SSH keys, or webhook URLs
> - real public or private IPs, tailnet URLs, domains, email addresses, or usernames
> - private logs, backups, SQLite databases, or full `docker inspect` / `ps` dumps
> - personal photos, documents, directory listings containing private filenames, or real media titles
> - real UUIDs, serial numbers, or device IDs unless you intentionally confirm they are harmless (anonymizing them is safer)

**Principles:**
1. Enter real passwords, tokens, and API keys **locally only** in `.env` (`chmod 600 .env`).
2. Do **not** run potentially destructive or privileged actions (`--apply`, formatting, `/etc/fstab` edits, firewall changes, `sysctl`/`udev`/`modprobe`, system updates, reboots, or exposing external ports) until you have reviewed and explicitly approved the proposed command.
3. Always run `--dry-run`, `docker compose config`, and `./scripts/run_tests.sh` first.

## Ready-to-Use AI Prompt (Copy & Paste)

Provide the AI with the files from this public blueprint repository (or its URL/archive — **not** your local `.env`!), then paste this prompt:

````text
I want to set up the public template "Self-Hosted Media Server Blueprint" locally on my own server exclusively for my own or lawfully obtained media.

Strictly follow these rules:
1. Do NOT ask me for real credentials, passwords, API keys, tokens, webhooks, IPs, domains, email addresses, private logs, photos, databases, .env contents, or real media titles. Use placeholders only, such as <MEDIA_DIR>, <BACKUP_DIR>, <TIMEZONE>, <API_KEY>, or example.invalid.
2. Do NOT propose external ports, public admin interfaces, automatic media deletions, automatic host/container updates, or automatic reboots. Preserve the secure defaults (127.0.0.1 binding, dry-run, fail-closed, mount canary).
3. Require my explicit approval before any risky or privileged action (sudo, /etc/fstab, sysctl/udev/modprobe, systemd, cron, firewall, --apply, or docker compose up with host devices), and explain both the risk and how to roll back.
4. Do not claim untested platform or hardware compatibility (ARM/x86/GPU/OS) as guaranteed; clearly mark unverified items for local checking.

Proceed step by step:
Step A - Local inventory (I will run commands myself and share only anonymized results):
- Give me read-only commands to inspect OS/architecture, CPU/RAM, free disk space, Docker/Compose versions, available mount points, GPU devices (such as /dev/dri), UID/GID, Docker socket GID, and video/render GIDs.
- Remind me to anonymize private paths, names, and IPs before replying.

Step B - Plan the configuration:
- Based on my anonymized details, recommend suitable values/placeholders for `.env` (PUID, PGID, DOCKER_GID, TIMEZONE, storage paths, CPU/RAM limits, MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE).
- Ask which optional overlays (e.g. GPU transcoding) and Compose profiles (monitoring, updates, autoheal, remote-cloudflare, remote-tailscale, tools) I actually need — leave everything unnecessary disabled.

Step C - Step-by-step setup with dry-run:
- Provide exact commands for: `.env.example` -> `.env` (chmod 600), `./scripts/setup_host.sh --dry-run`, `./scripts/run_tests.sh`, `docker compose config`, starting the core stack, `scripts/healthcheck.py`, and `scripts/backup_configs.sh --dry-run`.
- Tell me where to enter real secrets locally (never in chat!).

Step D - Final checklist:
- Checklist covering loopback binding, mount-guard verification (refuses to start without canary), backup/restore dry-run, and optional encrypted off-site backups.
````

## Example of Safe Anonymized Details You Can Share

```text
OS: Linux, architecture: x86_64
CPU/RAM: <CORES> cores, <RAM_GIB> GiB RAM
Docker / Compose: Docker <VERSION>, Compose v2.x
Storage: system SSD (<FREE_GIB> GiB free), separate data drive planned (<FREE_TIB> TiB free)
GPU: /dev/dri available (optional)
IDs: PUID=1000, PGID=1000, DOCKER_GID=<SET_LOCALLY>, VIDEO_GID=<SET_LOCALLY>, RENDER_GID=<SET_LOCALLY>
Optional profiles wanted: Jellyfin + monitoring only (no remote access, no autoheal)
```
