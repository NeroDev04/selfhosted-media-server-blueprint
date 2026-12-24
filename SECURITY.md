# Security Notes (`SECURITY.md`)

## Core Security Guarantees

1. **No public ports by default:**
   Every published port in `docker-compose.yml` binds to `${BIND_ADDRESS:-127.0.0.1}`. Access from a LAN or the internet requires deliberate reconfiguration or a properly secured reverse proxy / VPN.
2. **No public admin interfaces:**
   `beszel`, `dozzle`, `socket-proxy`, and `code-server` live in disabled profiles and bind to loopback only.
3. **No default passwords or embedded tokens:**
   `.env.example` contains only empty fields or `*.example.invalid` placeholders. `code-server` refuses to start via its entrypoint check without `CODE_SERVER_PASSWORD`, `socket-proxy` falls back to `65534:65534` without `DOCKER_GID` (no socket access), and `cloudflared`/`beszel-agent` receive no dummy tokens.
4. **Read-only media mount:**
   Jellyfin receives `${MEDIA_DIR}` with `:ro,rslave` by default.
5. **No automatic deletions, updates, or reboots:**
   - Media audit (`scripts/media_audit.py`) is strictly read-only.
   - `scripts/container_update_report.py` has no auto-update code path.
   - `scripts/docker_maintenance.sh` requires `--apply` plus explicit `DOCKER_PRUNE_*=true` flags per category.
   - `scripts/host_maintenance.py` requires `--apply` plus `host_updates_enabled: true`; rebooting additionally requires both `reboot.enabled: true` **and** `--allow-reboot`, plus kernel-count and weekly-cap checks.
6. **Secret hygiene in code and logs:**
   - `scripts/toolkit/http_client.py` masks query/log secrets (`api_key`, `apikey`, `token`, `password`, `secret`, `key`, `access_token`), `Bearer` tokens, and Discord webhook tokens.
   - `scripts/backup_configs.sh` excludes `.env` by default (`BACKUP_INCLUDE_ENV=false`).

## Risks of Optional Profiles (Read Before Enabling)

| Profile / Service | Risk | Recommendation |
| :--- | :--- | :--- |
| `monitoring` / `updates` (`socket-proxy`) | Exposes read-only Docker container/image metadata (which can include env metadata). | Keep on isolated `socket-proxy-net`; set `DOCKER_GID` accurately; never expose port `2375` externally. |
| `autoheal` | Mounts `/var/run/docker.sock` **read-write** (equivalent to broad host privileges if compromised). | Enable only if strictly needed; keep SHA-256 digest pin and label opt-in (`autoheal=true`). |
| `tools` (`code-server`) | Full browser-based IDE inside a container. | Keep loopback-only (`127.0.0.1`), use a strong password, workspace defaults to `:ro`, and stop when finished. |
| `remote-cloudflare` / `remote-tailscale` | Enables remote access to local services. | Enforce MFA / zero-trust policies, minimize exposed services, and never expose `socket-proxy`/`dozzle`/`beszel` without strong authentication. |
| `host_maintenance.py` as `root` | Runs OS package upgrades on the host. | Install only as a root-owned copy (`root:root 0750`) with a root-owned policy (`0644`); never run directly from a user-writable repo as root. |

## Handling Backup Archives

If you set `BACKUP_INCLUDE_ENV=true`, the resulting `.tar.gz` archive contains plaintext secrets. Keep backup directories/archives restricted (`0700`/`0600`) and encrypt off-site copies (for example with `rclone crypt`, `age`, or `restic`).

## Reporting Security Issues

Please report vulnerabilities confidentially using GitHub **Private vulnerability reporting** (`Security` → `Advisories`) — no private email address is published intentionally.
