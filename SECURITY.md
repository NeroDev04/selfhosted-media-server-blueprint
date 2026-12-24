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
   - `scripts/media_sync.py` defaults to `MEDIA_SYNC_DRY_RUN=true` (requires `--apply` **and** `MEDIA_SYNC_DRY_RUN=false` for mutating calls), all 12 optional task loops default to `MEDIA_SYNC_ENABLE_*=false` (triple opt-in), and `MEDIA_SYNC_RETENTION_DELETE_ENABLED=false` (triple gate including `jit_write_probe()` for retention deletions).
   - **Access synchronization (`sync_access.py`):** disabled by default; rejects wildcard usernames/folders, unknown folders, symlinks, and unapproved `EnableAllFolders`/`IsAdministrator` grants; requires an explicit JSON map, bounded `MEDIA_SYNC_ACCESS_MAX_CHANGES`, and matching `MEDIA_SYNC_ACCESS_CONFIRM_HASH` (`map_sha256`); writes `previous_policy` rollback snapshots before mutating.
   - **Deletion & request synchronization (`run_deletion_sync_task`):** requires triple opt-in **plus** `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true`, `mount_ok=true`, `MEDIA_SYNC_DELETION_MAX_PER_CYCLE`, and matching `MEDIA_SYNC_DELETION_CONFIRM_HASH` (`plan_sha256`); skips protected tags, active playback sessions, and active downloads; writes `recovery_log` metadata before removal.
   - **Live Discord progress cards (`sync_live_cards.py`):** disabled by default; allows `https://` webhooks/posters only (blocking private/loopback poster IPs and embedded URL credentials), disables mentions (`allowed_mentions: {"parse": []}`), enforces HTTP `429 Retry-After` cooldowns, and masks webhook tokens.
   - `scripts/bootstrap_stack.py` defaults to dry-run, only configures root folders/tags/download-client/Jellyfin-connect when `--apply` is passed, never touches indexers or Usenet servers, and never echoes keys.
   - Favorites are protected even in stage 3 unless `MEDIA_SYNC_STAGE3_DELETE_FAVORITES=true` is explicitly set.
   - `scripts/container_update_report.py` has no auto-update code path.
   - `scripts/docker_maintenance.sh`, `scripts/setup_host.sh`, `scripts/setup_wizard.py`, `scripts/cpu_thermal_limit.py`, and `scripts/host_maintenance.py` all default to dry-run.
6. **Secret hygiene (no secret echoing):**
   - `scripts/toolkit/http_client.py` masks query/log secrets (`api_key`, `apikey`, `token`, `password`, `secret`, `key`, `access_token`), `Bearer` tokens, and webhook tokens.
   - `scripts/toolkit/sync_cards.py` sanitizes every event and progress card field.
   - `scripts/backup_configs.sh` excludes `.env` by default (`BACKUP_INCLUDE_ENV=false`).
   - `scripts/setup_wizard.py` never prompts for or writes real secrets.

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
