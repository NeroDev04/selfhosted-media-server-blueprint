# Optional AI-Assisted Setup (`AI_SETUP.md`)

Using an AI assistant is **completely optional**. You can configure the entire stack via `python3 scripts/setup_wizard.py` or manually with [QUICKSTART.md](QUICKSTART.md).

If you give this public blueprint repository to an AI assistant as context, it can help pick the right optional profiles, overlays, paths, and resource limits for your hardware — **without you sharing any real secrets or personal data**.

## Mandatory Privacy & Safety Rules

> [!CAUTION]
> **NEVER upload to an AI or paste into a prompt:**
> - real `.env` files, passwords, API keys, tokens, SSH keys, or webhook URLs
> - Usenet provider accounts, indexer URLs/keys, or private server details
> - real public or private IPs, tailnet URLs, domains, email addresses, or usernames
> - private logs, backups, SQLite databases, or full `docker inspect` / `ps` dumps
> - personal photos, documents, directory listings with private filenames, or real media titles
> - real UUIDs, serial numbers, or device IDs unless anonymized

**Principles:**
1. Enter real credentials **locally only** inside `.env` (`chmod 600 .env`) or directly inside each loopback-bound web UI.
2. Never run privileged or destructive actions (`--apply`, `MEDIA_SYNC_DRY_RUN=false`, `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true`, `sudo`, `/etc/fstab`, `sysctl`/`udev`/`modprobe`, firewall changes, updates, reboots, or exposing external ports) until you have reviewed and explicitly approved them.
3. Always run dry-runs, `scripts/setup_wizard.py`, `scripts/media_sync.py --config-check`, `docker compose config`, and `./scripts/run_tests.sh` first.

## Ready-to-Use AI Prompt (Copy & Paste)

Provide the AI with the files from this public blueprint repository (never your local `.env`!), then paste this prompt:

````text
I want to adapt the public template "Self-Hosted Media Server Blueprint" locally for my own or lawfully authorized media (optionally including my own authorized Usenet workflows).

Strictly follow these rules:
1. Do NOT ask me for real credentials, passwords, API keys, tokens, webhooks, Usenet provider accounts, indexer credentials/URLs, IPs, domains, email addresses, private logs, photos, databases, .env contents, or real media titles. Use placeholders only (<MEDIA_DIR>, <BACKUP_DIR>, <TIMEZONE>, <API_KEY>, example.invalid).
2. Do NOT propose external ports, public admin interfaces, preconfigured indexers/providers, automatic media deletions, automatic host/container updates, or automatic reboots. Keep safe defaults (127.0.0.1 binding including Caddy `--profile proxy`, dry-run, MEDIA_SYNC_DRY_RUN=true, MEDIA_SYNC_RETENTION_DELETE_ENABLED=false, MEDIA_SYNC_ENABLE_*=false, MEDIA_SYNC_INSTALL_FFMPEG=false, fail-closed mount canary).
3. Require my explicit approval before any risky or privileged action (sudo, /etc/fstab, sysctl/udev/modprobe, systemd, cron, firewall, --apply, disabling dry-run, or mounting host GPU/Docker sockets), and explain both the risk and the rollback path.
4. Do not claim untested platform or hardware compatibility (ARM/x86/GPU/OS) as guaranteed; clearly mark unverified items for local testing.

Proceed step by step:
Step A - Local inventory (I run commands myself and reply with anonymized results only):
- Provide read-only commands (or `python3 scripts/setup_wizard.py`) to inspect OS/architecture, CPU/RAM, free disk space, Docker/Compose versions, mount points, GPU devices (/dev/dri), UID/GID, Docker socket GID, and video/render GIDs.
- Remind me to anonymize private paths, names, and IPs before sharing output.

Step B - Plan modular profiles and configuration:
- Recommend suitable values/placeholders for `.env` (PUID, PGID, DOCKER_GID, TIMEZONE, storage paths, `--tier auto|compact|balanced|performance` resource limits, auto-detected MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE).
- If I want optional `media-sync` parity modules (all OFF by default), explain their dry-run preview first and note required safety confirmations: `MEDIA_SYNC_LIVE_CARDS_ENABLED` (official Discord `https://` webhook only, `minimize_data=true` default, local secret), `MEDIA_SYNC_ENABLE_ACCESS_SYNC` (local JSON copied from `templates/media-sync/access-map.example.json` + concrete live `plan_sha256`), `MEDIA_SYNC_ENABLE_COLLECTION_SYNC` (local JSON copied from `templates/media-sync/collections-policy.example.json` + concrete `plan_sha256`, BoxSet groupings only), `MEDIA_SYNC_ENABLE_DELETION_SYNC` (concrete `plan_sha256` + expiry + cap + metadata-only `recovery_log`, NOT a media-file backup), `MEDIA_SYNC_ENABLE_SEASON_QUARANTINE` (reversible same-device file quarantine — disk space stays used until manual purge — + `scripts/season_quarantine.py --action restore|resume`, separate `MEDIA_SYNC_SEASON_QUARANTINE_PURGE_ENABLED` + `purge_plan_sha256` for unlink), `MEDIA_SYNC_ENABLE_AUTO_RETENTION` (separate opt-in automatic 3-stage retention with NO extra quarantine wait — frees disk space immediately via `*arr` API, requires `MEDIA_SYNC_AUTO_RETENTION_CONFIRM_IRREVERSIBLE=true`, `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true`, `MEDIA_SYNC_DRY_RUN=false`, `--apply`, bounded `MEDIA_SYNC_AUTO_RETENTION_MAX_PER_CYCLE=1`, and optional `MEDIA_SYNC_AUTO_RETENTION_ALLOWED_ROOTS`; keep `ALLOW_DELETE_LAST_SEASON=false` unless explicitly wanted), `MEDIA_SYNC_FAVORITE_SYNC_REMOVE_UNFAVORITED` (optional bidirectional favorite tag removal), `MEDIA_SYNC_ENABLE_ORPHAN_IMPORT`, `MEDIA_SYNC_RETENTION_SEASON_LEVEL`, `MEDIA_SYNC_ENABLE_UNFOUND_MOVIES`, `MEDIA_SYNC_ENABLE_SAB_QUEUE_CONTROL`, `MEDIA_SYNC_ENABLE_FORCE_IMPORT`, and `MEDIA_SYNC_ENABLE_SAB_TUNING_APPLY`. For optional Jellyfin branding/CSS/dashboard settings, point me to `scripts/jellyfin_config.py` + `templates/jellyfin/`. For optional bare-metal thermal unit, point me to `host/systemd/cpu-thermal-limit.service.example`. For Recyclarr starter profiles, point me to `templates/recyclarr/radarr-hd-bluray-web.yml.example` and `sonarr-hd-bluray-web.yml.example`. Never ask for real usernames, webhook URLs, or local JSON/YAML secrets in chat.
- Ask which optional overlays (gpu-intel, gpu-vaapi-generic, gpu-nvidia, thermal-linux-example) and profiles (media-management, usenet, requests, retention, quality-profiles, automation, monitoring, updates, autoheal, remote-cloudflare, remote-tailscale, proxy, tools) I actually need — keep everything else disabled.
- If I want quality profiles (`quality-profiles`), point me to `scripts/recyclarr_presets.py` (official TRaSH `trash_id` references only, optional `--naming jellyfin-id`, safe defaults `upgrade.allowed: false`, `delete_old_custom_formats: false`, `reset_unmatched_scores.enabled: false`; ensure `${CONFIG_DIR}/recyclarr` is writable by `PUID:PGID` and `RECYCLARR_API_KEY` >=32 chars is set locally) or `templates/recyclarr/` and official Recyclarr / TRaSH-Guides docs instead of inventing bundled profiles.
- If I ask about optional `bootstrap_stack.py` first-run presets (`--preset conservative`), keep separate Block B options (`--jellyfin-id-naming`, `--delay-minutes <15..1440>`, `--sab-low-impact`, `--arr-auto-unmonitor`, `--arr-delete-empty-folders`) strictly opt-in/off by default, explain each side effect and readback check, and never recommend enabling torrent or overwriting customized user values implicitly.

Step C - Step-by-step dry-run setup:
- Give exact commands for: `python3 scripts/setup_wizard.py` (with `--tier auto`), optional `--write-env`, `./scripts/setup_host.sh --dry-run --profiles <PROFILES>`, `./scripts/run_tests.sh`, `docker compose config`, `python3 scripts/media_sync.py --mock-demo`, `python3 scripts/media_sync.py --config-check`, starting selected profiles, optional `python3 scripts/bootstrap_stack.py --loopback --dry-run` (remind me to enter local API keys in `.env` myself — NEVER ask for them in chat!), `FIRST_RUN.md` post-start wiring checks, `scripts/healthcheck.py`, and `./scripts/backup_configs.sh --dry-run`.
- Remind me to enter real secrets and authorized provider/indexer settings strictly locally (never in chat).

Step D - Final safety checklist:
- Confirm loopback-only bindings (including `--profile proxy` if enabled), mount guard refuses startup without canary, media-sync remains dry-run with `MEDIA_SYNC_ENABLE_*=false` and retention deletion off, backup/restore dry-run works, and off-site backups are encrypted.
````

## Example of Safe Anonymized Details You Can Share

```text
OS: Linux, architecture: x86_64
CPU/RAM: <CORES> cores, <RAM_GIB> GiB RAM
Docker / Compose: Docker <VERSION>, Compose v2.x
Storage: system SSD (<FREE_GIB> GiB free), separate media drive planned (<FREE_TIB> TiB free)
GPU: /dev/dri available (optional)
IDs: PUID=1000, PGID=1000, DOCKER_GID=<SET_LOCALLY>, VIDEO_GID=<SET_LOCALLY>, RENDER_GID=<SET_LOCALLY>
Profiles wanted: Jellyfin + media-management + automation (dry-run) + monitoring
```
