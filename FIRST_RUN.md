# First-Run Wiring, Storage Layout & Operations Guide (`FIRST_RUN.md`)

> [!WARNING]
> **Public Beta (`v0.4.0-beta.2` — Pre-release):** All services bind to `127.0.0.1` by default. Follow these steps in an isolated test environment with synthetic media first, keep `MEDIA_SYNC_DRY_RUN=true`, and enter all secrets strictly locally (never committed to Git). See [CHANGELOG.md](CHANGELOG.md) for upgrade instructions and known limits.

This guide explains how to connect the modular opt-in profiles after `docker compose up -d`, how storage paths behave, how to access Jellyfin from your LAN safely, and how to test backups or roll back upgrades.

## 1. Storage Layout: Single-Tier vs. Two-Tier

Both layouts share the same container paths (`/data` and `/data/media`), so every profile stays consistent:

```text
DATA_ROOT (/data inside containers)
├── .mount_ok                    # Canary for DATA_ROOT
├── media_sync_state.json        # Created by optional media-sync
├── usenet/                      # Optional staging (when --profile usenet enabled)
│   ├── incomplete/
│   └── complete/
└── media/                       # MEDIA_DIR (/data/media inside containers)
    ├── .mount_ok                # Canary for MEDIA_DIR (required by mount guard)
    ├── movies/
    └── tv/
```

| Layout | Disk Setup | Move Behavior | Setting in `.env` |
| :--- | :--- | :--- | :--- |
| **Single-Tier** | `DATA_ROOT` and `MEDIA_DIR` on the **same** filesystem/mount | Fast hardlinks / atomic moves inside `/data` | `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false` |
| **Two-Tier** | Fast SSD for `CONFIG_DIR` + `DATA_ROOT/usenet`; separate HDD/NAS for `MEDIA_DIR` | Cross-filesystem copy+move from SSD staging to HDD (prevents filling SSD during imports) | `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true` |

> [!NOTE]
> Even in **Two-Tier** mode, keep an empty `${DATA_ROOT}/media` mountpoint directory on `DATA_ROOT` (`setup_host.sh` creates it automatically) so Docker can mount `${MEDIA_DIR}` at `/data/media` inside containers where `/data` is read-only (`jellyfin`, `maintainerr`).

> [!TIP]
> Pre-create profile directories before starting Docker so bind mounts are owned by your user (`PUID:PGID`) instead of `root`:
> ```bash
> ./scripts/setup_host.sh --dry-run --profiles media-management,usenet,automation
> ./scripts/setup_host.sh --apply --profiles media-management,usenet,automation
> ```
> Add `--create-canary` only **after** verifying that your real media disk is mounted (`setup_host.sh` creates both `DATA_ROOT/.mount_ok` and `MEDIA_DIR/.mount_ok`, deduplicates identical paths, and refuses to run when `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true` detects an unmounted fallback on the same filesystem).

## 2. Internal Docker URLs vs. Host Loopback URLs

Containers on `media-net` reach each other by **service name**. Your browser reaches them over `127.0.0.1` (or SSH port forwarding):

| Service | Host Loopback URL (Browser) | Internal Compose URL (Service-to-Service) | Where to Find API Key Locally |
| :--- | :--- | :--- | :--- |
| `jellyfin` | `http://127.0.0.1:8096` | `http://jellyfin:8096` | Dashboard → API Keys |
| `sabnzbd` | `http://127.0.0.1:8080` | `http://sabnzbd:8080` | Config → General → API Key |
| `prowlarr` | `http://127.0.0.1:9696` | `http://prowlarr:9696` | Settings → General → Security |
| `radarr` | `http://127.0.0.1:7878` | `http://radarr:7878` | Settings → General → Security |
| `sonarr` | `http://127.0.0.1:8989` | `http://sonarr:8989` | Settings → General → Security |
| `bazarr` | `http://127.0.0.1:6767` | `http://bazarr:6767` | Settings → General → Security |
| `seerr` | `http://127.0.0.1:5055` | `http://seerr:5055` | Settings → General → API Key |
| `maintainerr` | `http://127.0.0.1:6246` | `http://maintainerr:6246` | N/A (status/exclusions need no key here) |

`scripts/setup_wizard.py` can prefill the **non-secret** internal URLs automatically for the profiles you select; **all API keys stay empty** and must be entered locally inside `.env` (`chmod 600 .env`).

## 3. Recommended First-Run Wiring Order

1. **Jellyfin (`default`):** Open `http://127.0.0.1:8096`, complete the wizard, add libraries pointing to `/data/media/movies` and `/data/media/tv` (read-only mount). **For local filesystems**, enable **Enable real time monitoring** (`EnableRealtimeMonitor=true`) right when creating each library — on Jellyfin `12.4.0`, libraries created via API default to `false`, leaving newly imported files invisible until the default 12h `Scan Media Library` task (even `POST /Library/Media/Updated` returning `204` does not scan when `EnableRealtimeMonitor=false`). **Important (empty-library `inotify` quirk on Jellyfin `12.4.0`):** even with `EnableRealtimeMonitor=true`, an *empty* library does not register directory `inotify` watches on its initial scan (and `POST /Library/Media/Updated` `204` has no effect until at least one item is indexed). When `media-sync` is enabled with **both** `MEDIA_SYNC_DRY_RUN=false` **and** `--apply` (via Compose override — see step 9), its built-in one-time initializer (`MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN=true`, dry-run respected) triggers **one** coalesced `POST /Library/Refresh` after the first real imported movie/episode file lands in an empty monitored local library, verifies indexing (`TotalRecordCount > 0`), and never rescans populated libraries periodically (verified in `4 s` with `0600` state and zero extra scans after restart). Note that `media_server_checks.media_playable()` enforces `MIN_RUNTIME_TICKS = 10_000_000` (`1 s`) and `MIN_MEDIA_SIZE_BYTES = 10 * 1024 * 1024` (`10 MiB`), so tiny synthetic video fixtures smaller than `10 MiB` are intentionally treated as unplayable. **Manual alternative (when `media-sync` is disabled or on NFS/SMB mounts):** after importing the first file into an empty local library, trigger **one** manual `Scan Media Library` in Jellyfin Dashboard (or keep manual scans / the scheduled 12h fallback on NFS/SMB, where `inotify` has no real-time guarantee). Create an API key if you enable `seerr`, `healthcheck.py --jellyfin-url`, `bootstrap_stack.py`, `install.py --doctor` library inspection, or `media-sync`. Note: Jellyfin `12.4.0` requires `Authorization: MediaBrowser Token="<KEY>"` for direct API requests (legacy `X-Emby-Token` / `X-MediaBrowser-Token`-only headers return `401`).
2. **SABnzbd (`usenet`, optional):** Open `http://127.0.0.1:8080`, set temporary folder to `/data/usenet/incomplete`, completed folder to `/data/usenet/complete`, configure **only your own authorized Usenet server** locally, define categories (e.g. `movies`, `tv`), and add `sabnzbd` to **Config → Special → `host_whitelist`** (e.g. `sabnzbd,localhost,127.0.0.1`). By default SABnzbd only trusts its container ID, so `*arr` apps and `media-sync` connecting to `http://sabnzbd:8080` otherwise hit `HTTP 403 hostname verification failed` (surfaced as HTTP 400 in `*arr` validation). Keep host checking and authentication **enabled** — do not disable them or clear the whitelist.
3. **Prowlarr (`usenet`, optional):** Open `http://127.0.0.1:9696`, add only authorized indexers locally, then connect Apps:
   - Radarr URL: `http://radarr:7878` (Prowlarr Server: `http://prowlarr:9696`)
   - Sonarr URL: `http://sonarr:8989` (Prowlarr Server: `http://prowlarr:9696`)
4. **Radarr & Sonarr (`media-management`, optional):**
   - **Shortcut (optional API bootstrap):** after placing `RADARR_API_KEY`, `SONARR_API_KEY`, `SABNZBD_API_KEY`, and `JELLYFIN_API_KEY` locally in `.env`, preview and optionally apply root folders, protection tags, SABnzbd download client, and Jellyfin notification links (never touches indexers or Usenet servers):
     ```bash
     python3 scripts/bootstrap_stack.py --loopback --dry-run
     python3 scripts/bootstrap_stack.py --loopback --apply
     # Optional conservative first-run presets (Radarr 7.x / Sonarr 4.x / SABnzbd 5.x only):
     python3 scripts/bootstrap_stack.py --loopback --preset conservative --preset-lang en --dry-run
     python3 scripts/bootstrap_stack.py --loopback --preset conservative --preset-lang de --apply
     # Optional opt-in for existing LOCAL Jellyfin movies/tvshows libraries (not NFS/SMB):
     python3 scripts/bootstrap_stack.py --loopback --enable-jellyfin-realtime-monitor --dry-run
     python3 scripts/bootstrap_stack.py --loopback --enable-jellyfin-realtime-monitor --apply
     ```
     *Note:* `bootstrap_stack.py` and `python3 scripts/install.py --doctor` inspect `EnableRealtimeMonitor` per relevant Jellyfin library **read-only** when `JELLYFIN_API_KEY` is configured, and **never** reconfigure existing libraries unless you explicitly pass `--enable-jellyfin-realtime-monitor --apply` (which preserves all other `LibraryOptions` fields verbatim).
     *What `--preset conservative` configures (strictly opt-in, default `none`):* runs **SABnzbd safe presets before dependent `*arr` download-client links** (so fresh stacks succeed on the first apply; if a SABnzbd prerequisite fails, dependent client POSTs are skipped instead of fired blindly), fills **only untouched upstream default fields**, and saves an atomic `0600` non-secret pre-write snapshot (`runtime/bootstrap-presets-backup.json` by default; aborts fail-closed if the backup cannot be written):
     - **Radarr (`7.x`) & Sonarr (`4.x`):** neutral Jellyfin-friendly naming (`{Movie CleanTitle} ({Release Year}) [{Quality Full}]` / `{Series CleanTitle} ({Series Year}) - S{season:00}E{episode:00} - {Episode CleanTitle} [{Quality Full}]`), `downloadPropersAndRepacks=doNotPrefer`, `minimumFreeSpaceWhenImporting=2048`, `importExtraFiles=true`, and optional German UI locale (`--preset-lang de`: Monday start, `HH:mm`, `YYYY-MM-DD`, and `uiLanguage=4` verified live via `HTTP 202` + GET readback on `radarr:7.1.2` / `sonarr:4.0.20`).
     - **SABnzbd (`5.x`):** staging dirs `/data/usenet/incomplete` & `/data/usenet/complete`, `auto_browser=0`, `check_new_rel=0`, optional `language=de`, ensures `movies`/`tv` categories exist, and **additively** appends `sabnzbd` to `host_whitelist` (keeping host checking ON and skipping if `*` is already configured).
     - **Separate opt-in flags (ALL default OFF / `0`, usable with `--preset conservative` or standalone; readback-verified after apply, `0600` backup first, never overwrites customized values, triggers zero searches/downloads/renames/deletes):**
       - `--jellyfin-id-naming`: uses `[imdbid-{ImdbId}]` (Radarr) and `[tvdbid-{TvdbId}]` (Sonarr) only when `rename=false` and naming equals upstream defaults (use **either** this standalone flag **or** `recyclarr_presets.py --naming jellyfin-id`, not both).
       - `--delay-minutes <15..1440>` (e.g. `180`): sets `usenetDelay` and `bypassIfHighestQuality=false` only on the single untouched default delay profile (`tags=[]`, `usenetDelay=0`, `bypassIfHighestQuality=true`); **preserves `enableTorrent`, `torrentDelay`, and `preferredProtocol` verbatim** (no blanket torrent activation).
       - `--delay-bypass-cf-score <1..100000>` (requires `--delay-minutes > 0`): additionally sets `bypassIfAboveCustomFormatScore=true` and `minimumCustomFormatScore=<INT>` (e.g., `10000`) while keeping torrent settings untouched and preserving any customized non-zero score.
       - `--arr-remove-completed` / `--arr-remove-failed` (separate booleans, **default `false`** — upstream `*arr` schema defaults to `true`): opt-in to clear completed/failed SABnzbd history items automatically after import/failure. Leaving both `false` keeps debugging/recovery history intact.
       - `--prowlarr-anime-categories` (default `false`): new Sonarr apps in `prowlarr:3.2.1` already ship `[5070]` upstream; this opt-in adds `animeSyncCategories=[5070]` (`TV/Anime`) to **existing empty** entries without creating indexers or overwriting customized anime categories. Extended categories (`2070/2080/2090` Movies DVD/WEB-DL/x265, `5060/5080` TV Sport/Documentary) remain manual/individual.
       - **Sonarr `Allowed Hosts` note:** keep the upstream English UI label (`Allowed Hosts`) as-is — do not translate or patch it.
       - `--sab-low-impact`: verified `sabnzbd:5.2.0-ls288` misc allowlist only — `ignore_samples=1`, `no_dupes=2` (`nodupes-pause`), `no_smart_dupes=2` (`nodupes-pause`; replaces deprecated `no_series_dupes` which SAB 5.2.0 auto-migrates/resets), `pause_on_post_processing=1`, `nice="-n 19"`, `ionice="-c3"`.
       - `--sab-safety`: verifies/enforces portable, non-surprising `sabnzbd:5.2.0-ls288` integrity defaults — `safe_postproc=1`, `sfv_check=1`, `fail_hopeless_jobs=1`, `deobfuscate_final_filenames=1`, `enable_recursive=1`, `enable_par_cleanup=1`, `flat_unpack=0`, `folder_rename=1`, `direct_unpack=0`. **Responsibility boundary with `media-sync`:** `pause_on_post_processing=1` and `direct_unpack=0` match `sync_queue.py` (`MEDIA_SYNC_ENABLE_SAB_TUNING_APPLY`), while host-sized `direct_unpack_threads` (default `3`), `cache_limit` (`1G`), and `par2_threads` (`0`) stay strictly manual/`sync_queue.py`-owned. Verified `5.2.0-ls288` notes: `empty_postproc` returns `null` (unsupported by `set_config`); policy-dependent keys (`unwanted_extensions=[]`, `action_on_unwanted_extensions=0` [`2`=abort], `cleanup_list=[]`, `history_retention=""`, `queue_limit=20`, `enable_season_sorting=1`, `auto_disconnect=1`, `req_completion_rate=100.2`) remain manual so downloads are never surprisingly rejected.
       - `--arr-auto-unmonitor`: separate opt-in setting `autoUnmonitorPreviouslyDownloadedMovies` / `Episodes=true` (prevents re-downloading deleted items).
       - `--arr-delete-empty-folders`: separate opt-in setting `deleteEmptyFolders=true` (removes empty folders only during `*arr` scans; never deletes media files or triggers scans during apply).
     - **Never changed / fail-closed:** user-customized values (`skipped_customized`), unsupported major versions (`skipped_unsupported_version`), authentication, API keys, Usenet servers, indexers, forced quality upgrades, and automatic deletions. Jellyfin (optional `--enable-jellyfin-realtime-monitor` for local drives only), Seerr, and Prowlarr indexers stay guided manual steps. All 14 bootstrap opt-ins (`enable_jellyfin_realtime_monitor` plus the preset flags above) are mirrored in `scripts/web_panel.py --enable-apply` (defaults OFF / `0`, nonce + `plan_sha256`-gated).
     *Port & URL priority:* CLI `bootstrap_stack.py --loopback` resolves host-side loopback ports in order `os.environ` > `--env-file` > default (`7878`/`8989`/`9696`/`8080`/`8096`) and always connects to `http://127.0.0.1:<port>` (keeping in-container service-to-service URLs strictly internal on `media-net`). Both `scripts/web_panel.py` and `python3 scripts/install.py --doctor` read ports strictly from `--env-file` (no shell widening) and fail closed on invalid port values.
   - Or manually: set root folders `/data/media/movies` / `/data/media/tv`, download client `sabnzbd:8080`, Connect → Jellyfin (`http://jellyfin:8096`), and protection tags (`keep`, `favorite`, `protected`).
5. **Bazarr (`media-management`, optional):** Optional basic API wiring (`--bazarr-link`: `Radarr`/`Sonarr` links only) and optional safe container defaults (`--bazarr-defaults`: `auto_update=false` + idempotent UTF-8/embedded-subtitle checks in `general`; 0 subtitle providers, 0 profiles, 0 auth changes, `0600` backup): `python3 scripts/bootstrap_stack.py --env-file .env --loopback --profiles media-management --bazarr-link --bazarr-defaults --dry-run` (then `--apply --yes`; both default OFF). Configure languages, scores, and your own subtitle providers locally — see [SERVICE_SETUP.md](SERVICE_SETUP.md) (Deutsch: [SERVICE_SETUP.de.md](SERVICE_SETUP.de.md)).
   - *SABnzbd `host_whitelist` with `--preset none`:* if `sabnzbd` is missing from `host_whitelist`, `bootstrap_stack.py` blocks the dependent `*arr` download-client link instead of triggering `HTTP 400`. Add the exact internal hostname locally (never `*`, keep host checking ON) or opt in via `--sab-allow-internal-host` / `--preset conservative`.
6. **Quality Profiles (`quality-profiles`, optional):** Pre-create `${CONFIG_DIR}/recyclarr` writable by `PUID:PGID` (`./scripts/setup_host.sh --apply --profiles quality-profiles` — unwritable `/config` causes an `Autofac` / `UnauthorizedAccessException` on `/config/state`) and set `RECYCLARR_API_KEY` (>=32 chars via `openssl rand -hex 32`) **or** `RECYCLARR_API_KEY_FILE` locally in `0600` `.env` (required by Recyclarr v9 server; no fixed default, no host port published; initial startup also needs outbound access to fetch TRaSH-Guides when uncached). Default `RECYCLARR_MEM_LIMIT=384m` prevents cgroup `OOMKilled` (Exit `137`) during concurrent `docker exec recyclarr recyclarr sync --preview` alongside the v9 server (older `.env` files with `128m` are never auto-changed; `install.py --doctor` warns in DE/EN below `384m` so you can raise it manually). Generate official TRaSH Guides `trash_id` references via `python3 scripts/recyclarr_presets.py --profile-lang <en|de> --resolution <1080p|4k> --storage-tier <compact|balanced|performance> --dry-run` (optional tuning: `--profile-variant alternative`, `--audio-tier compatible|hq`, `--codec-pref allow-x265`, `--exclude-dv-no-hdr`, `--naming jellyfin-id`; `upgrade.allowed: false`, `delete_old_custom_formats: false`, `reset_unmatched_scores.enabled: false`, hash-gated `--apply --confirm-plan <sha256>`), start with `docker compose --profile quality-profiles up -d recyclarr`, preview via `exec recyclarr recyclarr sync --preview`, and **explicitly run `docker compose --profile quality-profiles restart recyclarr` after editing config files**. Note: Recyclarr v9 also loads split config files from `/config/configs/*.yml` automatically without `--config` (alongside `${CONFIG_DIR}/recyclarr/recyclarr.yml`). Observed upstream `recyclarr:9.1.0` note: Quality Sizes sometimes only clear on a **follow-up** `sync` (e.g. `28` pending after the first DE-1080p sync → `0/0/0` after a second sync; DE-4K may reach `0/0/0` immediately). Observed German TRaSH profile scoring: `German DL +11000`, `German +10000`, `minFormatScore 0` (DE+original preferred, English not forced, DE/EN single-language fallback, no auto-upgrades). See [templates/recyclarr/README.md](templates/recyclarr/README.md) for the exact tuning coverage matrix and fallbacks.
7. **Seerr (`requests`, optional, pinned `v3.5.2`):** Connect to Jellyfin (`http://jellyfin:8096`; create at least one Jellyfin library before finishing the Seerr wizard), Radarr (`http://radarr:7878`), and Sonarr (`http://sonarr:8989`) — guided checklist (roles, `partial_requests_enabled` already `true` upstream on `v3.5.2`, UI label **Enable Automatic Search** = inverse of `preventSearch`, regions) in [SERVICE_SETUP.md](SERVICE_SETUP.md).
8. **Maintainerr (`retention`, optional):** Connect to Jellyfin/Radarr/Sonarr and test any rules carefully in preview/dry-run mode first — see [SERVICE_SETUP.md](SERVICE_SETUP.md) for `forceSeerr`, `arrAction`, and `visibleOnHome=false` notes (zero auto-created destructive rules).
9. **`media-sync` (`automation`, optional):** Copy the non-secret internal URLs (or let `setup_wizard.py` prefill them) and local API keys into `.env`, verify with `python3 scripts/media_sync.py --config-check`, and leave `MEDIA_SYNC_DRY_RUN=true` and `MEDIA_SYNC_RETENTION_DELETE_ENABLED=false` while observing initial logs.
   - **Double opt-in for any mutating action (intentional safety gate):** `compose/media-sync.Dockerfile` uses `CMD ["python", "-u", "/app/media_sync.py"]` (without `--apply`), so setting `MEDIA_SYNC_DRY_RUN=false` in `.env` **alone intentionally keeps dry-run active**. To enable live mutations after reviewing logs, add a local Compose override passing `--apply` (validated with `docker compose config --quiet`):
     ```yaml
     # compose.override.local.yml (keep local)
     services:
       media-sync:
         command: ["python", "-u", "/app/media_sync.py", "--apply"]
     ```
     ```bash
     docker compose -f docker-compose.yml -f compose.override.local.yml --profile automation up -d media-sync
     ```
     Destructive or high-impact modules additionally require their own explicit task flags (`MEDIA_SYNC_ENABLE_*=true`), and deletions further require `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true`, confirmation flags (`MEDIA_SYNC_AUTO_RETENTION_CONFIRM_IRREVERSIBLE=true` for `auto_retention`), or matching `plan_sha256` hashes (for `deletion_sync`, `access_sync`, `collection_sync`, and `season_quarantine`). All optional active task loops default to `false`:
   - Core loops: `MEDIA_SYNC_ENABLE_AUTO_IMPORT`, `MEDIA_SYNC_ENABLE_QUEUE_HEALING`, `MEDIA_SYNC_ENABLE_BACKLOG_SEARCH`, `MEDIA_SYNC_ENABLE_FAVORITE_SYNC`, `MEDIA_SYNC_ENABLE_MAINTAINERR_GUARD` (`MEDIA_SYNC_MAINTAINERR_MIN_AGE_DAYS=60` + episode favorites), `MEDIA_SYNC_ENABLE_DELETION_SYNC` (also requires `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true` + matching `MEDIA_SYNC_DELETION_CONFIRM_HASH` from preview `plan_sha256` + cap `MEDIA_SYNC_DELETION_MAX_PER_CYCLE=3`), `MEDIA_SYNC_ENABLE_REQUEST_HEALING`, `MEDIA_SYNC_ENABLE_USENET_CLEANUP` (optional `MEDIA_SYNC_INCOMPLETE_DIR`).
   - Extended parity modules (all default `false`): `MEDIA_SYNC_LIVE_CARDS_ENABLED`, `MEDIA_SYNC_ENABLE_ACCESS_SYNC` (`templates/media-sync/access-map.example.json` + `plan_sha256`), `MEDIA_SYNC_ENABLE_COLLECTION_SYNC` (`templates/media-sync/collections-policy.example.json` + `plan_sha256`, BoxSet groupings only), `MEDIA_SYNC_ENABLE_ORPHAN_IMPORT` (settled single-match orphaned downloads), `MEDIA_SYNC_RETENTION_SEASON_LEVEL` (proposal-only), `MEDIA_SYNC_ENABLE_SEASON_QUARANTINE` (reversible same-device quarantine; requires RW media override + non-overlapping same-device `MEDIA_SYNC_SEASON_QUARANTINE_DIR`; restore/resume via `scripts/season_quarantine.py`; separate `MEDIA_SYNC_SEASON_QUARANTINE_PURGE_ENABLED` + `purge_plan_sha256` for unlink), `MEDIA_SYNC_SEASON_QUARANTINE_AUTO_RESUME_SAB` (only resumes daemon-owned pauses), `MEDIA_SYNC_ENABLE_AUTO_RETENTION` (separate opt-in automatic 3-stage retention matching 80/90/95% hysteresis + 60-day initial-import rule with NO extra quarantine wait; frees disk space immediately via `*arr` API; requires `MEDIA_SYNC_AUTO_RETENTION_CONFIRM_IRREVERSIBLE=true`, `MEDIA_SYNC_RETENTION_DELETE_ENABLED=true`, `MEDIA_SYNC_DRY_RUN=false`, and `--apply`; defaults to `MAX_PER_CYCLE=1` and `ALLOW_DELETE_LAST_SEASON=false`), `MEDIA_SYNC_FAVORITE_SYNC_REMOVE_UNFAVORITED` (optional bidirectional favorite tag sync), `MEDIA_SYNC_ENABLE_UNFOUND_MOVIES`, `MEDIA_SYNC_ENABLE_SAB_QUEUE_CONTROL`, `MEDIA_SYNC_ENABLE_FORCE_IMPORT`, and `MEDIA_SYNC_ENABLE_SAB_TUNING_APPLY`. Note: `deletion_sync` `recovery_log` stores **metadata/request IDs only** — it is NOT a media-file backup; use `sync_season_quarantine.py` for reversible same-device file quarantine.
   - **Optional Jellyfin branding/CSS & dashboard settings:** copy `templates/jellyfin/branding-profile.example.json` (and optionally `custom-theme.example.css`), preview with `python3 scripts/jellyfin_config.py --profile <LOCAL.json>`, and apply only with `--confirm-hash <plan_sha256> --apply` (writes a `0600` pre-write backup snapshot). No unlicensed themes or patched binaries are bundled.

## 4. Safe LAN or Reverse-Proxy Access (Optional)

The default `BIND_ADDRESS=127.0.0.1` prevents unintended exposure. Choose one explicit option if you want playback on other devices:

- **Opt-in Caddy profile (`--profile proxy`):** copy [templates/caddy/Caddyfile.example](templates/caddy/Caddyfile.example) to `${CONFIG_DIR}/caddy/Caddyfile`, set `PROXY_DOMAIN` in `.env`, run `./scripts/setup_host.sh --apply --profiles proxy`, and start with `--profile proxy` (binds strictly to `127.0.0.1:8088/8448` by default until you explicitly configure external ports/firewall).

- **SSH port forward (quick local test):** `ssh -L 8096:127.0.0.1:8096 <user>@<host>`
- **Private mesh VPN (recommended for remote access):** enable `--profile remote-tailscale` (userspace mode) or your own WireGuard tunnel; keep admin tools (`radarr`, `sonarr`, `sabnzbd`, `dozzle`, `beszel`, `socket-proxy`) off the public internet.
- **Reverse proxy with TLS (Caddy / Nginx / Traefik):** keep `BIND_ADDRESS=127.0.0.1`, run the proxy locally or via a dedicated Docker network, terminate HTTPS with valid certificates, and forward WebSocket headers for Jellyfin (`/socket`):
  ```nginx
  # Minimal Nginx snippet for Jellyfin (adapt domain/TLS locally)
  location / {
      proxy_pass http://127.0.0.1:8096;
      proxy_set_header Host $host;
      proxy_set_header X-Real-IP $remote_addr;
      proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
      proxy_set_header X-Forwarded-Proto $scheme;
      proxy_buffering off;
  }
  location /socket {
      proxy_pass http://127.0.0.1:8096;
      proxy_http_version 1.1;
      proxy_set_header Upgrade $http_upgrade;
      proxy_set_header Connection "upgrade";
      proxy_set_header Host $host;
  }
  ```
- **LAN-only Jellyfin:** only change `BIND_ADDRESS` to your host's LAN IP (not `0.0.0.0`) if your firewall restricts access to trusted subnets, and keep management UIs loopback-only via a separate Compose override.

## 5. Optional `ffprobe`, Modern Banners & Fresh `media-sync` Rebuild After Updates

`media-sync` defaults to a minimal stdlib-only Alpine image (`MEDIA_SYNC_INSTALL_FFMPEG=false`, `MEDIA_SYNC_INSTALL_BANNERS=false`).
- Set `MEDIA_SYNC_INSTALL_FFMPEG=true` in `.env` if you want `ffprobe` inside the container.
- Set `MEDIA_SYNC_INSTALL_BANNERS=true` in `.env` if you want optional pinned Pillow + Noto fonts (`requirements-banners.txt`) for `modern` composite cinema-hero PNG banners (`classic` and text-only modes remain pure stdlib).
- **Important after pulling Blueprint updates or changing build flags:** explicitly rebuild `media-sync` so an older cached local image does not silently miss newly added modules (e.g. `scripts/toolkit/sync_first_import_scan.py`):

```bash
docker compose --profile automation build media-sync
docker compose --profile automation up -d --no-deps media-sync
```

## 6. Backup → Restore Smoke Test Checklist

Before trusting backups on a real library, verify one full round trip in a temporary folder:

```bash
./scripts/backup_configs.sh --dry-run
./scripts/backup_configs.sh
# Inspect latest archive safely without touching live data:
./scripts/restore_from_backup.sh --dry-run "$(ls -1t ./runtime/backups/mediaserver_configs_*.tar.gz | head -n 1)"
```

## 7. Upgrade & Rollback Runbook

For a guided, digest-pinned, backup-gated CLI workflow (dry-run default, `--no-deps --pull never`, zero `:latest`, zero prune, zero Web Panel update route):

```bash
# 1. Read-only dry-run plan (shows exact plan_sha256, risks, active stream/queue checks)
python3 scripts/update_stack.py --services radarr --target radarr=lscr.io/linuxserver/radarr:<TAG>@sha256:<DIGEST> --lang en

# 2. Apply ONLY the exact reviewed plan (pass --lang de for German; add --allow-major for major bumps)
python3 scripts/update_stack.py --services radarr --target radarr=lscr.io/linuxserver/radarr:<TAG>@sha256:<DIGEST> --apply --confirm-plan <PLAN_SHA256>
```

Manual equivalent:

1. Run a fresh backup (`./scripts/backup_configs.sh`).
2. Read upstream release notes for every image you plan to bump (breaking DB migrations, plugin compatibility, config schema changes).
3. Update the pinned image tag in `.env` (never blindly switch to `:latest`).
4. Validate: `docker compose config >/dev/null` and `./scripts/run_tests.sh`.
5. Pull and recreate only the affected service: `docker compose up -d --no-deps <service>` (add matching `--profile` flag if optional). When upgrading the Blueprint itself with `automation` enabled, also rebuild `media-sync` (`docker compose --profile automation build media-sync && docker compose --profile automation up -d --no-deps media-sync`).
6. Verify health: `docker compose ps` and `python3 scripts/install.py --doctor`.
7. **Rollback:** inspect container logs and DB migration notes first — never blindly restore SQLite if the new image already migrated schema. Restore the previous pinned image reference in `.env`, recreate only that service (`--no-deps --pull never`), and test any SQLite restore into an isolated folder with `scripts/restore_from_backup.sh`.

## 8. Optional EBML Media Integrity Guard & Hooks (Opt-In, Non-Destructive)

The base `docker-compose.yml` does **not** mount integrity hooks by default. To enable lightweight stdlib EBML header checks (<= 128 KiB read + targeted 16-byte seeks; zero full scans, zero `ffprobe`, zero automatic deletions):

1. **Include the optional overlay when starting `usenet` / `media-management`:**
   ```bash
   docker compose \
     -f docker-compose.yml \
     -f compose/integrity-hooks.yml \
     --profile usenet \
     --profile media-management \
     up -d
   ```
2. **SABnzbd pre-import hook (optional):**
   - Set `script_can_fail = 1` in SABnzbd (`Config -> Switches -> Queue`) so exit code `2` marks confirmed truncated jobs as `Failed` (preventing Radarr/Sonarr import).
   - Select `/scripts/sab_integrity_hook.py` as the category/default post-processing script. Confirmed defects write a `.media_integrity_blocked` marker (never deleting files) that `media-sync`'s optional `auto_import`, `force_import`, `orphan_import`, and `usenet_cleanup` tasks skip. Ambiguous headers (`unclear`) log a JSONL warning and exit `0`.
3. **Radarr & Sonarr post-import hook (optional):**
   - Add a **Custom Script** notification (`On Download` / `On Upgrade`) pointing to `/scripts/arr_post_import_hook.sh` (POSIX `sh`, no Python required inside Alpine containers).
   - It verifies file existence, non-zero size, copy size against the source file (when present), and 4-byte EBML magic (`1a45dfa3`), writing JSONL events to `/config/logs/integrity_post_import.jsonl`. Note that a non-zero exit logs an error in `*arr` history without deleting the imported file.
4. **Optional host watcher (`watch`):**
   - See the commented example in `host/crontab.example` running `scripts/media_integrity_guard.py watch` with explicit paths (no hardcoded defaults).
   - Alerts are sent only when `--alert` is passed and `NOTIFY_WEBHOOK_URL` is configured (`NOTIFY_FORMAT=generic` default or `discord` opt-in). First run seeds log/API/JSONL offsets silently so existing history does not spam alerts. Failed webhook deliveries are queued atomically (`0600` + `fsync`) in a bounded deduplicated `pending_alerts` retry queue (max `50`, `10` attempts, `60s..3600s` backoff, `7d` TTL) so outages never silently drop integrity alerts (`--dry-run` writes zero files).
   - **Expert-only `oom_score_adj` tuning (not in beginner wizard):** All 20 Compose services plus `thermal-linux-example.yml` expose `${<SVC>_OOM_SCORE_ADJ:-0}` (neutral portable default `0`, zero extra capabilities; listed in `EXPERT_COMPOSE_ONLY_ALLOWLIST`). Optional rootful suggestions are commented inside `.env.example` (keep `0` on restricted hosts/user namespaces if negative adjustments are rejected).

## 9. Rootless Docker Notes & Upstream Log Hygiene

- **Recommended default:** **Standard rootful Docker** (where `PUID:PGID` matches your host user directly) is the primary CI-verified, full-stack-tested, and recommended operating mode.
- **Rootless Docker is NOT claimed as fully supported:** Under rootless Docker (`RootlessKit`), container `PUID > 0` maps into your host `/etc/subuid` range (observed on Ubuntu 26.04.1 ARM64 / rootless Docker `29.10.2`: `PUID=501` → host `st_uid=524788`). Independent full-stack E2E tests hit reproducible `EACCES` / subuid bind-mount failures across `media-sync`, `seerr`, `maintainerr`, `beszel`, `*arr` root folders, and live backup archiving (5 SQLite snapshots ok, tar archiving failed). As a result:
  - `bootstrap_stack.py --discover-keys` and the Web Panel keep owner checks **strictly fail-closed** (refusing subuid-owned `config.xml` / `0600` `sabnzbd.ini` with `EACCES` rather than relaxing ownership checks).
  - Host-created `/data/media/movies` or `/data/media/tv` directories appear owned by `0:0` inside the container, so LinuxServer images running as `PUID > 0` may lack write permission (`HTTP 400` in Radarr/Sonarr when adding root folders).
  - Note: `docker unshare` does **not** exist in the Docker CLI (`podman unshare` is Podman-only).
- **Safe, honest options (never use `chmod 777`, blanket owner bypasses, `root` as default, or recursive `chown` of existing data):**
  1. **Recommended:** Use standard **rootful Docker** where `PUID:PGID` matches your host user directly (verified full-stack pass on ARM64 rootful VM).
  2. **Manual key path if experimenting on rootless Docker:** Leave key discovery **OFF** and enter API keys manually in your local `0600` `.env` file.
  3. **Known limitation for rootless bind mounts:** No live-verified least-privilege rootless remap is bundled here; `media-sync`, `seerr`, `maintainerr`, `beszel`, root-folder writes, and live backup archiving remain unsupported on rootless `PUID > 0`.
- **Fixed container & network names (parallel stacks limit):** `docker-compose.yml` uses fixed `container_name` values and fixed network names (`media-net`, `socket-proxy-net`). Even with a different `COMPOSE_PROJECT_NAME`, starting two instances on the same Docker daemon collides. `installer_core.check_start_readiness()` (and `install.py --doctor`) fail closed when an existing container or network belongs to a different project; run separate instances on separate Docker daemons/VMs.
- **Monitoring & Autoheal least privilege:** `socket-proxy` publishes **zero host ports** (strictly internal `socket-proxy-net`, GET-only). `beszel-agent` connects internally to `http://beszel:8090` and `tcp://socket-proxy:2375` without `network_mode: host` or raw `/var/run/docker.sock` (container metrics and host CPU/RAM/disk work; network counters reflect the container interface). `autoheal` runs as non-root `65534:${DOCKER_GID:-65534}` (matching `socket-proxy`, works on both `root:docker 0660` and non-root-owned `docker`-group sockets without host `chown`/`chmod`); set `DOCKER_GID` locally in `.env`.
- **Upstream log hygiene:** Some upstream `*arr` releases (observed on Sonarr `4.0.20` during validation failures) can log `apikey` query parameters unredacted inside container logs on errors. Treat container logs as sensitive, never share raw log bundles publicly, and rotate API keys if they were ever exposed. The Blueprint's own `http_client.py` never returns raw upstream error bodies to the Web Panel UI.
