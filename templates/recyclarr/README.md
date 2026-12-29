# Optional Recyclarr Starter Template (`--profile quality-profiles`)

This blueprint intentionally does **not** redistribute private quality profiles or third-party TRaSH-Guides YAML files. Create your own local config under `${CONFIG_DIR}/recyclarr/recyclarr.yml` using the official documentation:

- **Recyclarr documentation:** https://recyclarr.dev/
- **TRaSH-Guides (Radarr / Sonarr quality & custom formats):** https://trash-guides.info/

## Starter Skeletons (Placeholders Only)
- [recyclarr.yml.example](recyclarr.yml.example) — combined minimal skeleton.
- [radarr-hd-bluray-web.yml.example](radarr-hd-bluray-web.yml.example) — neutral Radarr HD-1080p starter profile (no bundled TRaSH IDs or language rules).
- [sonarr-hd-bluray-web.yml.example](sonarr-hd-bluray-web.yml.example) — neutral Sonarr HD-1080p starter profile (no bundled TRaSH IDs or language rules).

## Optional Profile Reference Generator (`scripts/recyclarr_presets.py`)

For a guided, hash-gated generator that writes **only** official TRaSH Guides `trash_id` references (zero bundled third-party YAML dumps, zero embedded API keys, zero indexers/providers, `upgrade.allowed: false`, `delete_old_custom_formats: false`, `reset_unmatched_scores.enabled: false`):

```bash
# 1. Dry-run preview (English or German profiles; 1080p or 4k; compact/balanced/performance)
python3 scripts/recyclarr_presets.py --services radarr,sonarr --profile-lang de --resolution 1080p --storage-tier balanced --lang de --human

# 2. Write exact reviewed plan (mode 0600; existing files require --allow-overwrite + create 0600 .bak)
python3 scripts/recyclarr_presets.py --services radarr,sonarr --profile-lang de --resolution 1080p --storage-tier balanced --apply --confirm-plan <PLAN_SHA256>

# 3. Optional tuning (defaults remain unchanged when omitted; official Recyclarr v9 group IDs only)
#    --profile-variant alternative   # DE 4K Alt (Radarr/Sonarr), EN 1080p/4K Alt (Sonarr); honest fallback otherwise
#    --audio-tier compatible|hq      # compatible: skip [Audio] Audio Formats where default (Radarr UHD/DE UHD)
#                                    # hq: add [Audio] Audio Formats where optional (Sonarr EN Alt)
#    --codec-pref allow-x265         # skip [Optional] Golden Rule HD/UHD x265 penalty group
#    --exclude-dv-no-hdr             # 4K only: add [HDR Formats] DV (w/o HDR fallback)
#    --naming jellyfin-id            # verified v9 naming: Radarr jellyfin-imdb / Sonarr jellyfin-tvdb
python3 scripts/recyclarr_presets.py --services radarr,sonarr --profile-lang de --resolution 4k \
  --profile-variant alternative --audio-tier compatible --codec-pref allow-x265 --exclude-dv-no-hdr --naming jellyfin-id --lang de --human
```

### Optional Tuning Matrix & Honest Limits (Verified on `recyclarr:9.1.0`)

| Option | Behavior | Verified Coverage | Fallback / Limit |
| :--- | :--- | :--- | :--- |
| `--profile-variant alternative` | Selects official TRaSH `(Alternative)` profile | Radarr/Sonarr DE 4K; Sonarr EN 1080p & 4K | No official Alt for Radarr EN 1080p/4K or DE 1080p → keeps standard + warning |
| `--audio-tier compatible` | `custom_format_groups.skip` on `[Audio] Audio Formats` (avoids favoring lossless/Atmos over stereo/DD+/AAC) | Radarr `UHD Bluray + WEB`, `[German] UHD Bluray + WEB` (+ Alt) | Not default on Radarr 1080p / `WEB 2160p` or Sonarr DE/EN standard → no-op + warning |
| `--audio-tier hq` | `custom_format_groups.add` on `[Audio] Audio Formats` | Sonarr EN `WEB-1080p/2160p (Alternative)` (optional group) | Already default on Radarr UHD/DE UHD; not published for Radarr 1080p / Sonarr DE → warning |
| `--codec-pref allow-x265` | `custom_format_groups.skip` on `[Optional] Golden Rule HD/UHD` | All Radarr/Sonarr 1080p & 4K profiles | Leaves codec selection unpenalized; does not force x265 |
| `--exclude-dv-no-hdr` | `custom_format_groups.add` on `[HDR Formats] DV (w/o HDR fallback)` | All Radarr/Sonarr 4K profiles | 1080p profiles skip with warning |
| `--naming jellyfin-id` | Emits `media_naming` (`folder`/`standard: jellyfin-imdb` for Radarr; `series: jellyfin-tvdb`, `season`/episodes `default` for Sonarr) | Verified live via `recyclarr:9.1.0 list naming` | Default `none` omits `media_naming` (byte-identical); does not rename existing files during generation |

All safety defaults stay unchanged unless explicitly opted in: `upgrade.allowed: false`, `delete_old_custom_formats: false`, `reset_unmatched_scores.enabled: false`, zero indexers/providers, zero embedded keys.

> **Naming coordination & `quality_definition` / `custom_format_groups` scope (`PR-CFG-10`):** Pick **one** naming manager — either standalone `bootstrap_stack.py --jellyfin-id-naming` (no Recyclarr required) **or** `recyclarr_presets.py --naming jellyfin-id` (if Recyclarr manages Radarr/Sonarr naming); **do not enable both**, because their format templates differ and one will overwrite or skip the other. Custom `quality_definition` floors (beyond Recyclarr's official `type: movie|series` defaults) and arbitrary third-party `custom_format_groups` overrides stay intentionally manual inside your local `recyclarr.yml` so zero third-party YAML dumps or personal size policies are bundled.

> [!NOTE]
> **Recyclarr v9.x Server/Sync, Required Local Key & Writable `/config`:** Starting in v9, Recyclarr runs an internal HTTP server (`recyclarr serve`, **no host port published**). Pre-create `${CONFIG_DIR}/recyclarr` owned by `PUID:PGID` (`./scripts/setup_host.sh --apply --profiles quality-profiles`) — if `/config` is not writable by `PUID:PGID`, startup crashes with an `Autofac.Core.DependencyResolutionException` / `UnauthorizedAccessException: Access to the path '/config/state' is denied`. Configure **either** `RECYCLARR_API_KEY` (minimum 32 characters; generate locally with `openssl rand -hex 32`) **or** `RECYCLARR_API_KEY_FILE` (container path to a `0600` key file) in your local `0600` `.env` before starting the `quality-profiles` profile. No default key is supplied, startup fails closed when missing or shorter than 32 characters, and initial startup requires outbound access to clone/update the official TRaSH-Guides repository (when no cache exists in `/config/resources`).
>
> ```bash
> # 1. Start Recyclarr v9 server internally (no host port published)
> docker compose --profile quality-profiles up -d recyclarr
>
> # 2. Preview changes safely before syncing
> docker compose --profile quality-profiles exec recyclarr recyclarr sync --preview
>
> # 3. After ANY change to recyclarr.yml, explicitly restart so the v9 server reloads it:
> docker compose --profile quality-profiles restart recyclarr
> docker compose --profile quality-profiles exec recyclarr recyclarr sync --preview
> ```
>
> **Memory limit (`RECYCLARR_MEM_LIMIT=384m` default):** Running `docker exec recyclarr recyclarr sync --preview` / `sync` alongside the v9 server peaked at ~272 MiB cgroup memory (including page cache) in isolated testing; the default is `384m` (`RECYCLARR_MEM_RESERVATION=32m`). Existing `.env` files are never auto-migrated — if your `.env` still specifies `RECYCLARR_MEM_LIMIT=128m`, bump it manually to `384m` (otherwise `exec recyclarr sync --preview` can trigger cgroup `OOMKilled` / Exit `137`; `install.py --doctor` emits a read-only DE/EN warning below `384m`).
>
> **German TRaSH profile & v9 config path note (observed on `recyclarr:9.1.0`):** The referenced official `[German] HD/UHD Bluray + WEB` profiles use `German DL` (`+11000`), `German` (`+10000`), and `minFormatScore: 0` (German + original audio preferred, English not strictly required, DE/EN single-language fallback, and **no automatic upgrades** because `upgrade.allowed: false`). Note that Recyclarr v9 loads split configs under `/config/configs/*.yml` automatically without `--config` (in addition to `${CONFIG_DIR}/recyclarr/recyclarr.yml`). On `recyclarr:9.1.0`, Quality Sizes sometimes only clear on a **follow-up** `sync` (observed on DE-1080p: `28` pending after the first `sync` → `0/0/0` after a second `sync`; DE-4K reached `0/0/0` immediately). Review upstream TRaSH docs before changing scores or enabling upgrades.

## Quick Local Setup (Manual Starter Skeleton)

1. Copy one of the starter templates above to `${CONFIG_DIR}/recyclarr/recyclarr.yml`.
2. Add your preferred language, quality definitions, and custom-format `trash_ids` from the official TRaSH-Guides.
3. Set `RECYCLARR_API_KEY` (or `RECYCLARR_API_KEY_FILE`) plus `RADARR_API_KEY` / `SONARR_API_KEY` locally in `0600` `.env` (never commit real keys or filled YAML configs to Git).
4. Start the server, preview before syncing, and explicitly restart after editing `recyclarr.yml`:
   ```bash
   docker compose --profile quality-profiles up -d recyclarr
   docker compose --profile quality-profiles exec recyclarr recyclarr sync --preview
   ```
