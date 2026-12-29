# Post-Start Service Setup Checklists (Bazarr, Seerr, Maintainerr & Optional Jellyfin Plugins)

Deutsch: [SERVICE_SETUP.de.md](SERVICE_SETUP.de.md)

This guide covers the remaining optional services that intentionally stay manual (or strictly opt-in) during first-run setup because they require personal sign-ins, individual provider accounts, policy choices, or hardware-specific tuning.

> [!NOTE]
> Zero subtitle providers, indexers, Usenet accounts, user accounts, destructive retention rules, or third-party plugin binaries are bundled or enabled automatically.

---

## 1. Bazarr (`--profile media-management`, pinned `v1.6.3-ls378`)

### Optional basic API wiring (Radarr/Sonarr links only)
- By default, `scripts/bootstrap_stack.py` leaves Bazarr completely manual (`bazarr_link=false`; also accepted as `bazarr_link` by `scripts/web_panel.py --enable-apply`).
- Opt in to wire **only** the internal `Radarr`/`Sonarr` host, port, base URL, SSL flag, and API key (zero subtitle providers, zero language profiles, zero auth changes, `0600` non-secret pre-write backup, GET readback verification, untouched defaults only):
  ```bash
  python3 scripts/bootstrap_stack.py --env-file .env --loopback --profiles media-management --bazarr-link --dry-run
  python3 scripts/bootstrap_stack.py --env-file .env --loopback --profiles media-management --bazarr-link --apply --yes
  ```
- Optional `--discover-keys` reads `auth.apikey` from `<CONFIG_DIR>/bazarr/config/config.yaml` with full `O_NOFOLLOW` checks only when `--bazarr-link` is explicitly enabled (manual `BAZARR_API_KEY` in `.env` always wins).

### Manual checklist
1. **API key & auth:** Confirm authentication matches your local exposure policy (keep `BIND_ADDRESS=127.0.0.1` unless behind an authenticated reverse proxy). API key lives under *Settings → General → Security*.
2. **Languages & profile:** Under *Settings → Languages*, enable only the languages you need and create a language profile (e.g., preferred language with optional forced/secondary track and cutoff matching your household preference).
3. **Matching scores:** Keep conservative minimum scores (series typically higher than movies due to release naming variance) to avoid out-of-sync subtitles.
4. **Embedded subtitles & upgrades:** Decide whether `use_embedded_subs` fits your library, and enable subtitle upgrades only if you want periodic re-checks (configure a bounded window so providers are not hammered).
5. **Subtitle providers:** Add only your own authorized provider accounts/keys under *Settings → Providers*.

---

## 2. Seerr (`--profile requests`, pinned `v3.5.2`, unpatched upstream)

Seerr stays unpatched upstream and requires personal Jellyfin owner sign-in before an API key or settings exist, so it is intentionally **not** API-automated.

1. **First-run owner sign-in:** Open `http://127.0.0.1:5055` and sign in with your own Jellyfin admin account.
2. **Least-privilege roles & default permissions:** Under *Settings → Users*, avoid granting auto-approve, manage-requests, or admin flags by default; enable permissions per user intentionally.
3. **Partial TV requests:** Enable *Partial Requests* (`partial_requests_enabled`) if users should request individual seasons instead of entire series.
4. **Locale & regions:** Set your UI locale, *Discover Region*, and *Streaming Region* (e.g., `DE` or your own region) under *Settings → General*.
5. **Radarr / Sonarr links:** Connect `http://radarr:7878` and `http://sonarr:8989` with your preferred default quality profile, root folder (`/data/media/movies` / `/data/media/tv`), `enableSeasonFolders`, and conservative minimum availability (e.g., `released`).
6. **API key (optional):** Only create an API key if you enable `media-sync` request/retention integration (`SEERR_API_KEY` in `0600` `.env`).

---

## 3. Maintainerr (`--profile retention`, pinned `3.34.0`)

Maintainerr stays **strictly free of auto-created deletion rules**. Media remains mounted read-only (`/data/media:ro,rslave`).

1. **Connections:** Connect Jellyfin (`http://jellyfin:8096`), Radarr (`http://radarr:7878`), Sonarr (`http://sonarr:8989`), and optionally Seerr (`http://seerr:5055`).
2. **Test safely first:** Start with preview/dry-run evaluation and review matched items before enabling any collection action.
3. **Important rule/collection flags:**
   - **`forceSeerr`:** When enabled, Maintainerr also removes/clears matching Seerr requests upon deletion. Only enable if you explicitly want requests cleared with deleted media.
   - **`arrAction`:** Controls the Radarr/Sonarr action when an item expires (e.g., unmonitor vs permanent file deletion). Prefer non-destructive/unmonitor actions until rules are fully verified.
   - **`visibleOnHome` / `visibleOnRecommended`:** Keep **disabled (`false`)** so temporary cleanup collections do not clutter user home screens.
4. **Exclusions & guard integration:** Maintainerr `3.34.0` global and group exclusions are respected by `MEDIA_SYNC_ENABLE_MAINTAINERR_GUARD` (opt-in, default `false`). Never assume rules are safe without verifying favorites and exclusion entries.

---

## 4. Optional Jellyfin Plugins & Hardware-Dependent Tuning

Plugins are **never** bundled or pre-installed. Add repositories manually under *Jellyfin Dashboard → Plugins → Repositories*, install from *Catalog*, and restart Jellyfin. Always verify ABI compatibility after updating the pinned image (`lscr.io/linuxserver/jellyfin:12.4ubu2604-ls65`).

### Documented optional plugin repositories

| Plugin | Upstream Repository | Manifest URL | Documented Compatibility / Notes |
| :--- | :--- | :--- | :--- |
| **Intro Skipper** | https://github.com/intro-skipper/intro-skipper | `https://intro-skipper.org/manifest.json` | Version-aware manifest (returns empty/error in a regular browser — add inside Jellyfin). Documented requirement: Jellyfin `12.0.0+` (`12.4.0+`) and Jellyfin FFmpeg `7.1.3-1+` with Chromaprint (pinned image ships `ffprobe 8.1.3-Jellyfin`). |
| **Moonbase** | https://github.com/Moonfin-Client/Plugin | `https://raw.githubusercontent.com/Moonfin-Client/Plugin/refs/heads/master/manifest.json` | Companion plugin for Moonfin clients. Documented requirement: Jellyfin `10.10+`; verify exact `12.4` ABI match in Catalog before enabling. |
| **SeerrFin** | https://github.com/varunaditya-plus/SeerrFin | `https://raw.githubusercontent.com/varunaditya-plus/SeerrFin/main/manifest.json` | Documented requirement: Jellyfin `12.0+`, running Seerr instance, **and** the **File Transformation** plugin (e.g., `https://www.iamparadox.dev/jellyfin/plugins/manifest.json`). |
| **Streamyfin** | https://github.com/streamyfin/jellyfin-plugin-streamyfin | `https://raw.githubusercontent.com/streamyfin/jellyfin-plugin-streamyfin/main/manifest.json` | Companion plugin for Streamyfin clients (dual-targeted builds for `10.11+` / `12.x`). Prefer the stable manifest above over `manifest-unstable.json` and confirm Catalog ABI. |

> [!TIP]
> Third-party plugins run inside the Jellyfin server process with full server privileges. Only install plugins you actively need and remove any that report *Malfunctioned* after server upgrades.

### Hardware-dependent Jellyfin tuning (opt-in only)
- **VA-API / GPU transcoding:** Enable one matching overlay (`compose/gpu-intel.yml`, `compose/gpu-vaapi-generic.yml`, or `compose/gpu-nvidia.yml`). Codec support (H.264/HEVC/10-bit/AV1), low-power encoding, tone mapping, and `EnableThrottling` depend entirely on your host GPU/driver — verify inside Jellyfin *Dashboard → Playback → Transcoding* rather than copying foreign XML files.
- **Trickplay & chapter image extraction:** CPU, disk I/O, and cache storage scale steeply with library size; enable per library intentionally.
- **Low-RAM / Low-CPU systems:** Apply `LibraryScanFanoutConcurrency=1` and `ParallelImageEncodingLimit=1` via `scripts/jellyfin_config.py` (dry-run + `plan_sha256` + `0600` pre-write backup).
- **Optional `ffprobe` probe-size wrapper:** [templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example](templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example) wraps `/usr/lib/jellyfin-ffmpeg/ffprobe` (present in pinned `12.4ubu2604-ls65` as `ffprobe 8.1.3-Jellyfin`) to cap `-probesize` / `-analyzeduration` **only when those flags are passed** (default `50M` / `10M`, format-validated; no hard `timeout`). Re-test after every Jellyfin image update.

---

See also: [FIRST_RUN.md](FIRST_RUN.md) · [FEATURES.md](FEATURES.md) · [SECURITY.md](SECURITY.md)
