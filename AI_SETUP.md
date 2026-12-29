# Optional AI-Assisted Setup (`AI_SETUP.md`)

Using an AI assistant is **completely optional**. You can configure the entire stack via the guided installer (`python3 scripts/install.py` or `--lang de`), the loopback Web Control Panel (`python3 scripts/web_panel.py`), `python3 scripts/setup_wizard.py`, or manually with [QUICKSTART.md](QUICKSTART.md) and [FIRST_RUN.md](FIRST_RUN.md).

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
3. Always run read-only checks and dry-runs first: `python3 scripts/install.py --plan`, `python3 scripts/install.py --doctor`, `scripts/media_sync.py --config-check`, `docker compose config --quiet`, `./scripts/run_tests.sh`, `./scripts/backup_configs.sh --dry-run`, and `python3 scripts/update_stack.py` (dry-run default).

## Ready-to-Use AI Prompt (Copy & Paste)

Provide the AI with the files from this public blueprint repository (never your local `.env`!), then paste this prompt:

````text
I want to adapt the public template "Self-Hosted Media Server Blueprint" locally for my own or lawfully authorized media (optionally including my own authorized Usenet workflows).

Strictly follow these rules:
1. Do NOT ask me for real credentials, passwords, API keys, tokens, webhooks, Usenet provider accounts, indexer credentials/URLs, IPs, domains, email addresses, private logs, photos, databases, .env contents, or real media titles. Use placeholders only (<MEDIA_DIR>, <BACKUP_DIR>, <TIMEZONE>, <API_KEY>, example.invalid).
2. Do NOT propose external ports, public admin interfaces, preconfigured indexers/providers, automatic media deletions, automatic host/container updates, or automatic reboots. Keep safe defaults (127.0.0.1 binding including Caddy `--profile proxy`, dry-run, MEDIA_SYNC_DRY_RUN=true, no `--apply` on media-sync, MEDIA_SYNC_RETENTION_DELETE_ENABLED=false, MEDIA_SYNC_ENABLE_*=false, MEDIA_SYNC_ENABLE_SCAN_GUARD=false, MEDIA_SYNC_INSTALL_FFMPEG=false, MEDIA_SYNC_INSTALL_BANNERS=false, fail-closed mount canary).
3. Require my explicit approval before any risky or privileged action (sudo, /etc/fstab, sysctl/udev/modprobe, systemd, cron, firewall, --apply, --enable-apply, --start-stack, disabling dry-run, adding `--apply` to a media-sync Compose override, or mounting host GPU/Docker sockets), and explain both the risk and the rollback path.
4. Do not assume production credentials, external accounts, or untested hardware/platform compatibility: native CI covers Linux amd64/arm64 (404/404, 0 skips) with synthetic fixtures only; clearly flag hardware GPU/thermal overlays, rootless Docker (rootful recommended), live Discord webhook API, remote tunnels/ACME TLS, and macOS/Windows/Podman as requiring local verification.

Proceed step by step:
Step A - Local inventory (I run read-only commands myself and reply with anonymized results only):
- Provide read-only commands (such as `python3 scripts/install.py --check-prereqs --json` or `python3 scripts/install.py --doctor`) to inspect OS/architecture, CPU/RAM, free disk space, Docker/Compose versions, mount points, GPU devices (/dev/dri), UID/GID, Docker socket GID, and video/render GIDs.
- Remind me to anonymize private paths, names, and IPs before sharing output.

Step B - Plan modular profiles, installer config, and optional features:
- Use the shared config engine first: `scripts/install.py` (`--lang en|de`, schema `1.1.0` backwards-compatible with `1.0.0`, `--list-options`, `--tier auto|compact|balanced|performance`, `--profiles`, `--overlays`, `--plan --json`, `--resume` for interrupted recovery journals) or the local Web Control Panel (`python3 scripts/web_panel.py`, strictly read-only/plan-only by default; `--enable-apply` + optional `--authorized-data-root` is CLI-only on loopback, zero raw Docker socket).
- Recommend suitable values/placeholders for `.env` (PUID, PGID, DOCKER_GID, TIMEZONE, storage paths, resource limits, auto-detected MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE, `MEDIA_SYNC_LANG=en` with optional `NOTIFY_LANG` legacy fallback, `MEDIA_SYNC_LIVE_CARDS_MODE=simple|pipeline`, `MEDIA_SYNC_LIVE_CARDS_SHOW_REQUESTER=false`, `MEDIA_SYNC_LIVE_CARDS_SHOW_STORAGE=false`, `MEDIA_SYNC_LIVE_CARDS_POSTER_HOSTS`). Note: the 21 `<SVC>_OOM_SCORE_ADJ` keys stay neutral `0` on the expert Compose-only allowlist (not in beginner wizard). Never ask for secrets in chat.
- Ask which optional overlays (gpu-intel, gpu-vaapi-generic, gpu-nvidia, thermal-linux-example, integrity-hooks) and profiles (media-management, usenet, requests, retention, quality-profiles, automation, monitoring, updates, autoheal, remote-cloudflare, remote-tailscale, proxy, tools) I actually need — keep everything else disabled.
- Optional API wiring & safe first-run presets (`scripts/bootstrap_stack.py` v2, dry-run default, `--discover-keys` with `O_NOFOLLOW`, manual `.env` always wins, 0 indexers / 0 Usenet servers; ALL 14 opt-ins mirrored in `scripts/web_panel.py --enable-apply`):
  - Optional `--preset conservative` (`--preset-lang en|de`, untouched defaults only, `0600` pre-write backup, SAB presets run before dependent `*arr` clients).
  - Separate opt-ins (all default OFF / `0`): `--jellyfin-id-naming`, `--delay-minutes <15..1440>` (preserves torrent settings), `--delay-bypass-cf-score <1..100000>` (requires `--delay-minutes > 0`), `--sab-allow-internal-host` (exact hostname only, never `*`), `--sab-low-impact`, `--sab-safety` (verified `sabnzbd:5.2.0` integrity defaults), `--bazarr-link` (Bazarr 1.x Radarr/Sonarr links only, 0 providers), `--bazarr-defaults` (`auto_update=false` + provider-free `general` checks), `--prowlarr-anime-categories` (adds `[5070]` only to existing empty Sonarr apps; new upstream apps already ship `[5070]`), `--arr-auto-unmonitor`, `--arr-delete-empty-folders`, `--arr-remove-completed`, `--arr-remove-failed`, and `--enable-jellyfin-realtime-monitor` (LOCAL drives only, not NFS/SMB). Keep Sonarr's upstream `Allowed Hosts` UI label untranslated.
  - Point me to `SERVICE_SETUP.md` / `SERVICE_SETUP.de.md` for Bazarr, Seerr (`v3.5.2`: owner sign-in requiring ≥1 Jellyfin library, `partial_requests_enabled` already `true` upstream, UI label "Enable Automatic Search" = inverse of `preventSearch`, least-privilege roles), Maintainerr (no auto-created destructive rules; `templates/maintainerr/`), optional Jellyfin plugins, and hardware-dependent tuning.
- Optional quality profiles (`quality-profiles`): point me to `scripts/recyclarr_presets.py` (official TRaSH `trash_id` references only; optional `--profile-variant alternative`, `--audio-tier compatible|hq`, `--codec-pref allow-x265`, `--exclude-dv-no-hdr`, `--naming jellyfin-id`; safe defaults `upgrade.allowed: false`, `delete_old_custom_formats: false`, `reset_unmatched_scores.enabled: false`; hash-gated `--apply --confirm-plan <sha256>`) or `templates/recyclarr/` and official Recyclarr / TRaSH-Guides docs. Require writable `${CONFIG_DIR}/recyclarr` (`PUID:PGID`), `RECYCLARR_API_KEY` (>=32 chars) or `RECYCLARR_API_KEY_FILE`, and `RECYCLARR_MEM_LIMIT=384m` default (doctor warns below `384m`). Note: explicitly restart `recyclarr` after YAML edits; v9 also loads split configs from `/config/configs/*.yml` without `--config`; on `recyclarr:9.1.0`, Quality Sizes sometimes only clear on a follow-up `sync` (`0/0/0`).
- Optional `media-sync` parity modules (all OFF by default):
  - Emphasize **double opt-in**: `compose/media-sync.Dockerfile` omits `--apply`, so `MEDIA_SYNC_DRY_RUN=false` alone intentionally stays dry-run until `--apply` is also passed via a local Compose override (`command: ["python", "-u", "/app/media_sync.py", "--apply"]`). Always rebuild `media-sync` after Blueprint updates (`docker compose --profile automation build media-sync`).
  - Explain `MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN=true` (one-time refresh after first real import into an empty monitored local Jellyfin library; dry-run respected) and `media_server_checks.py`'s `10 MiB` / `1 s` playability floor for synthetic test fixtures.
  - Explain dry-run previews and extra safety gates for each module: `MEDIA_SYNC_ENABLE_SCAN_GUARD=false` (mount identity pinning + hysteresis; optional `MEDIA_SYNC_SCAN_GUARD_PAUSE_JELLYFIN_TASK=false`; cannot pause `inotify`/manual UI/`*arr` internal rescans), `MEDIA_SYNC_LIVE_CARDS_ENABLED` (`DISCORD_CARD_STYLE=modern|classic`, optional `MEDIA_SYNC_INSTALL_BANNERS=false` via `requirements-banners.txt`, official Discord `https://` webhook only, `minimize_data=true`), `MEDIA_SYNC_ENABLE_ACCESS_SYNC` (`templates/media-sync/access-map.example.json` + `plan_sha256`), `MEDIA_SYNC_ENABLE_COLLECTION_SYNC` (`templates/media-sync/collections-policy.example.json` + `plan_sha256`), `MEDIA_SYNC_ENABLE_DELETION_SYNC` (`plan_sha256` + metadata-only `recovery_log`), `MEDIA_SYNC_ENABLE_SEASON_QUARANTINE` (reversible same-device quarantine + `scripts/season_quarantine.py --action restore|resume`, separate purge flag + `purge_plan_sha256`), `MEDIA_SYNC_ENABLE_AUTO_RETENTION` (immediate irreversible `*arr` delete — requires `AUTO_RETENTION_CONFIRM_IRREVERSIBLE=true`, `RETENTION_DELETE_ENABLED=true`, `DRY_RUN=false`, `--apply`, `MAX_PER_CYCLE=1`, `ALLOW_DELETE_LAST_SEASON=false`), `MEDIA_SYNC_FAVORITE_SYNC_REMOVE_UNFAVORITED`, `MEDIA_SYNC_ENABLE_ORPHAN_IMPORT`, `MEDIA_SYNC_RETENTION_SEASON_LEVEL`, `MEDIA_SYNC_ENABLE_UNFOUND_MOVIES`, `MEDIA_SYNC_ENABLE_SAB_QUEUE_CONTROL`, `MEDIA_SYNC_ENABLE_FORCE_IMPORT`, and `MEDIA_SYNC_ENABLE_SAB_TUNING_APPLY`. Point to `scripts/jellyfin_config.py` + `templates/jellyfin/` for optional branding/CSS, and `host/systemd/cpu-thermal-limit.service.example` for optional bare-metal thermal unit. Never ask for real usernames, webhook URLs, or local JSON/YAML secrets in chat.

Step C - Step-by-step dry-run setup, diagnostics, backup/restore & controlled updates:
- Give exact commands in safe order:
  1. `python3 scripts/install.py --plan --profiles <PROFILES>` (optional `--lang de`, `--overlays <OVERLAYS>`, `--config-file installer-config.json`), then `--apply` only after review (creates `0600` `.env`/state, preserves existing secrets; `--start-stack` is a separate opt-in default NO; `--resume` handles interrupted recovery state).
  2. `./scripts/setup_host.sh --dry-run --profiles <PROFILES>`, `./scripts/run_tests.sh`, `docker compose config --quiet`, `python3 scripts/media_sync.py --mock-demo`, `python3 scripts/media_sync.py --config-check`.
  3. Start selected profiles only, then run `python3 scripts/install.py --doctor` (read-only exit codes `0`/`1`/`2`/`3`; checks recovery state, mounts, secret presence, container health, local HTTP, Recyclarr mem limit) and `python3 scripts/healthcheck.py ...`.
  4. Optional `python3 scripts/bootstrap_stack.py --env-file .env --loopback --profiles <PROFILES> --dry-run` (remind me to enter local API keys in `.env` myself — NEVER in chat!), plus `FIRST_RUN.md` and `SERVICE_SETUP.md` checklists.
  5. Backup & safe restore previews: `./scripts/backup_configs.sh --dry-run`, `./scripts/restore_from_backup.sh --dry-run <ARCHIVE>` (enforces `BACKUP_DEV`/`CONFIG_DEV`/`DATA_DEV != MIRROR_DEV`, preserves `compose/`/`scripts/`/`host/` subdirs, `plugins/configurations/`, `subtitles*`, `maintainerr/ui*`, and `requirements-banners.txt`; recommends `MIN_SQLITE_DBS=<count>` for production/migration archives; for older backups created before PR #81 without `requirements-banners.txt`, remind me to copy that file from the exact matching repo version before rebuilding `media-sync`).
  6. Controlled digest-pinned updates (CLI-only, never `:latest`, verified backup + rollback guide): `python3 scripts/update_stack.py --services <SVC> --target <SVC>=<IMAGE>@sha256:<DIGEST>` (dry-run default; `--apply --confirm-plan <PLAN_SHA256>` only after review).
- Remind me to enter real secrets and authorized provider/indexer settings strictly locally (never in chat).

Step D - Final safety checklist:
- Confirm loopback-only bindings (including `--profile proxy`), mount guard refuses startup without canary, `media-sync` stays dry-run (`MEDIA_SYNC_DRY_RUN=true`, no `--apply` override) with `MEDIA_SYNC_ENABLE_*=false` and retention deletion off, `install.py --doctor` is clean, backup/restore dry-run passes (with `requirements-banners.txt` present for rebuilds), and off-site backups are encrypted.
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
