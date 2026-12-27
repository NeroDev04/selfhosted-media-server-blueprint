# Security Notes (`SECURITY.md`)

## Core Security Guarantees

1. **No public ports by default:**
   Every published port in `docker-compose.yml` binds to `${BIND_ADDRESS:-127.0.0.1}` across the core stack and **all 13 optional profiles** (20 services). Remote/LAN exposure requires explicit user configuration behind TLS/authentication or a private VPN.
2. **No public admin interfaces or default passwords:**
   All secrets, API keys, passwords, tokens, and provider/indexer settings in `.env.example` are empty. `code-server` refuses to launch without `CODE_SERVER_PASSWORD`; `socket-proxy` falls back to `65534:65534` when `DOCKER_GID` is unset.
3. **Least-privilege media mounts:**
   `jellyfin`, `maintainerr`, and `media-sync` mount `MEDIA_DIR` **read-only** (`:ro,rslave`). Read-write access to `MEDIA_DIR` is granted only to the explicit opt-in `usenet` and `media-management` profiles.
4. **Fail-closed mount & API guards:**
   Media containers refuse to start if the mount canary is missing or shares a device ID with `/` (when `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true`). Retention planning refuses to act if mount integrity fails or any required API response is missing or malformed.
5. **No automatic deletions, updates, or reboots:**
   - `scripts/media_audit.py` is strictly read-only.
   - Optional `scripts/media_integrity_guard.py`, `scripts/sab_integrity_hook.py`, and `scripts/arr_post_import_hook.sh` (opt-in via `compose/integrity-hooks.yml`) are strictly non-destructive (never delete media/downloads; skip symlinks; ambiguous headers return `unclear`/exit `0`; webhook alerts validate `http`/`https`, reject credentials and redirects, redact secrets, and disable Discord mentions).
   - `scripts/media_sync.py` defaults to `MEDIA_SYNC_DRY_RUN=true` (requires `--apply` **and** `MEDIA_SYNC_DRY_RUN=false` for mutating calls), all 12 optional task loops default to `MEDIA_SYNC_ENABLE_*=false` (triple opt-in), and `MEDIA_SYNC_RETENTION_DELETE_ENABLED=false` (triple gate including `jit_write_probe()` for retention deletions).
   - **Access synchronization (`sync_access.py`):** disabled by default; rejects wildcard usernames/folders, duplicate server users/folders, unknown folders, symlinks, unapproved `EnableAllFolders`/`IsAdministrator` grants, and edits to existing admin accounts; requires an explicit JSON map, bounded `MEDIA_SYNC_ACCESS_MAX_CHANGES`, and matching `MEDIA_SYNC_ACCESS_CONFIRM_HASH` bound to the concrete live `plan_sha256` (`server_id`, `user_id`, previous & desired policies, expiry); re-verifies user state right before writing and persists `previous_policy` snapshots atomically before mutation.
   - **Deletion & request synchronization (`run_deletion_sync_task`):** requires triple opt-in **plus** `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true`, `mount_ok=true`, readable sessions/queues (fail-closed), `MEDIA_SYNC_DELETION_MAX_PER_CYCLE`, and matching `MEDIA_SYNC_DELETION_CONFIRM_HASH` bound to exact service/URL/ID/provider-ID/path/action/requests (with expiry); skips protected tags, favorites, duplicate titles, symlinks/outside paths, active playback sessions, and active downloads; re-verifies state immediately before deletion and persists `recovery_log` atomically (**metadata & request recovery only — NOT a media-file backup or quarantine**).
   - **Automatic 3-stage permanent retention (`sync_auto_retention.py`):** disabled by default (`MEDIA_SYNC_ENABLE_AUTO_RETENTION=false`); requires ALL explicit opt-ins (`ENABLE_AUTO_RETENTION=true`, `AUTO_RETENTION_CONFIRM_IRREVERSIBLE=true`, `RETENTION_DELETE_ENABLED=true`, `DRY_RUN=false`, `--apply`), non-symlink `MEDIA_SYNC_AUTO_RETENTION_ALLOWED_ROOTS` (defaults to `[MEDIA_DIR]`), bounded `MAX_PER_CYCLE=1` (max `5`), 6h `failed_cooldowns`, and separate `ALLOW_DELETE_LAST_SEASON=false` gate. Re-verifies mount, JIT write probe, path/symlink/device/identity, initial import age (NO upgrade reset, NO fallback if missing), ALL non-service users' favorites (`Movie,Series,Season,Episode`), keep tags, binge progress, active streams/queues, Maintainerr `processingQueue`/exclusions, and policy drift right before every delete; persists `auto_retention_journal` atomically before deleting via `*arr` API (**immediate irreversible disk reclamation, no blind `shutil.rmtree`**).
   - **Reversible season quarantine (`sync_season_quarantine.py`, `scripts/season_quarantine.py`):** disabled by default (`MEDIA_SYNC_ENABLE_SEASON_QUARANTINE=false`); requires same-device non-overlapping `MEDIA_SYNC_SEASON_QUARANTINE_DIR` (note: default `media-sync` container mounts `MEDIA_DIR` `:ro,rslave`), `plan_sha256` with expiry, `dateAdded` import-age check (fail-closed if missing), latest/single-season protection, favorites across ALL non-service Jellyfin users, keep tags, active playback (`SeriesName`) & queue protection, symlink/device checks, pre-move full re-check, and atomic `0600` manifest + journal persist before `os.rename`. Irreversible unlink (`--action purge --apply`) requires **both** `MEDIA_SYNC_SEASON_QUARANTINE_PURGE_ENABLED=true` **and** matching `purge_plan_sha256` (never calls `shutil.rmtree`).
   - **Collection/BoxSet sync (`sync_collections.py`):** disabled by default; explicit names/IDs only (wildcards rejected); verifies `Type == "BoxSet"` right before `DELETE` (media items never targeted); concrete `plan_sha256` + cap + atomic metadata snapshot.
   - **Jellyfin branding/CSS & client configurator (`scripts/jellyfin_config.py`):** dry-run default; allowlisted keys only; rejects symlinks, CSS > 64 KiB, `javascript:`, and external `@import` URLs; requires `plan_sha256` + atomic `0600` pre-write backup snapshot.
   - **Live Discord progress cards (`sync_live_cards.py`):** disabled by default; `minimize_data=true` by default (strips release/path tokens); refuses all HTTP redirects (`3xx`); enforces official Discord webhook host/path allowlist and `https://`-only allowlisted poster hosts with DNS-rebinding rejection (public IPs only); disables mentions (`allowed_mentions: {"parse": []}`); applies `429 Retry-After` and exponential `5xx` backoff plus per-cycle create burst capping (`max_creates_per_cycle=2`); strips webhook tokens/URLs from errors.
   - `scripts/bootstrap_stack.py` (v2) defaults to dry-run, requires `--yes` for non-interactive `--apply`, refuses redirects (`allow_redirects=False`) and external hosts (SSRF allowlist), blocks when installer recovery state is incomplete, reads optional `--discover-keys` strictly under `CONFIG_DIR` with full `O_NOFOLLOW` path-chain checks + ownership/mode/size caps + DTD/entity-rejected XML parsing (manual `.env` always wins), only links root folders/tags/download-client/Jellyfin-connect/Prowlarr-app-links (**0 indexers**), leaves Seerr/Bazarr guided manual, and never echoes keys.
   - Favorites are protected even in stage 3 unless `MEDIA_SYNC_STAGE3_DELETE_FAVORITES=true` is explicitly set.
   - `scripts/container_update_report.py` has no auto-update code path.
   - `scripts/docker_maintenance.sh`, `scripts/setup_host.sh`, `scripts/setup_wizard.py`, `scripts/cpu_thermal_limit.py`, and `scripts/host_maintenance.py` all default to dry-run.
6. **Secret hygiene (no secret echoing):**
   - `scripts/toolkit/http_client.py` masks query/log secrets (`api_key`, `apikey`, `token`, `password`, `secret`, `key`, `access_token`), `Bearer` tokens, and webhook tokens.
   - `scripts/toolkit/sync_cards.py` sanitizes every event and progress card field.
   - `scripts/backup_configs.sh` excludes `.env` by default (`BACKUP_INCLUDE_ENV=false`).
   - `scripts/setup_wizard.py` never prompts for or writes real secrets.
   - `scripts/install.py` / `scripts/toolkit/installer_core.py` reject secret keys in installer config/state files, never print or log secret values, refuse to overwrite existing `.env` or write to symlinks without explicit `--allow-overwrite` (creating a `0600` backup and keeping existing local secret values verbatim), require explicit confirmation for risky/destructive options, and never call `sudo`, touch firewall rules, run remote scripts, or start containers automatically (optional `--start-stack` / interactive prompt defaults strictly to NO and checks Docker, Compose config, mount canaries, and required local secret presence without printing values before starting only the selected stack).
   - `scripts/web_panel.py` (Phase 1) is strictly **read-only / plan-only** and loopback-only (`127.0.0.1` / `::1`): enforces constant-time token auth (`PANEL_AUTH_TOKEN` or ephemeral stderr token; rejected in query strings), `HttpOnly; SameSite=Strict` cookies + `X-CSRF-Token`, strict `Host`/`Origin`/`Sec-Fetch-Site` checks, strict CSP (zero inline code, zero external CDNs), 64 KiB JSON body cap, static file allowlist, secret/path redaction, and exposes zero apply/start/stop/delete/update/shell/Docker-socket endpoints.

## Risks of Optional Profiles (Read Before Enabling)

| Profile / Service | Risk | Mitigation |
| :--- | :--- | :--- |
| `usenet` / `media-management` | Containers receive RW access to `MEDIA_DIR` and hold local API keys / authorized provider credentials. | Bind to `127.0.0.1`; enable authentication inside each app; mount guard stays ON; back up encrypted. |
| `retention` (`maintainerr`) | Rules you create can delete media via Radarr/Sonarr APIs. | `MEDIA_DIR` mounted `:ro,rslave`; test rules in dry-run/preview mode; keep favorites/keep tags excluded. |
| `automation` (`media-sync`) | If double/triple opt-in is enabled, can adjust download limits, pause queues, emit webhooks, or delete retention candidates. | Defaults to dry-run + proposal-only + `SAB_THROTTLE_ENABLED=false`; runs `read_only: true`, `cap_drop: [ALL]`, non-root. |
| `monitoring` / `updates` (`socket-proxy`) | Exposes read-only Docker metadata (may include env metadata). | Keep on internal `socket-proxy-net`; never expose port `2375` externally. |
| `autoheal` | Mounts `/var/run/docker.sock` **read-write** (high privilege if compromised). | Disabled by default; SHA-256 digest pinned; label opt-in (`autoheal=true`) only. |
| `tools` (`code-server`) | Browser IDE inside a container. | Loopback only, mandatory password, workspace `:ro`; stop after use. |
| `remote-cloudflare` / `remote-tailscale` | External access path to local services. | Enforce MFA / zero-trust ACLs; never expose internal admin tools unauthenticated. |
| `proxy` (`caddy`) | Terminates HTTP/HTTPS and proxies to internal services when exposed beyond loopback. | Binds to `127.0.0.1:8088/8448` by default; expose only behind explicit firewall/TLS rules and keep admin UIs private. |
| `bootstrap_stack.py` | Reads local `.env` API keys to wire Radarr/Sonarr/SABnzbd/Jellyfin over loopback/internal URLs. | Dry-run by default; never touches indexers/Usenet servers; masks secrets in all outputs. |
| `host_maintenance.py` as `root` | Runs host package upgrades. | Install only as a root-owned copy (`0750`) with root-owned policy (`0644`); empty trusted-origin allowlist fails closed. |

## Backup Handling

If you enable `BACKUP_INCLUDE_ENV=true`, backup archives contain plaintext secrets. Restrict permissions (`0700`/`0600`) and encrypt off-site copies (`rclone crypt`, `age`, or `restic`).

## Reporting Security Issues

Please report vulnerabilities confidentially using GitHub **Private vulnerability reporting** (`Security` → `Advisories`) — no private email address is published.
