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
```

> [!NOTE]
> **Recyclarr v9.x Server/Sync & Required Local Key:** Starting in v9, Recyclarr runs an internal HTTP server (`recyclarr serve`, **no host port published**). Configure **either** `RECYCLARR_API_KEY` (minimum 32 characters; generate locally with `openssl rand -hex 32`) **or** `RECYCLARR_API_KEY_FILE` (container path to a `0600` key file) in your local `0600` `.env` before starting the `quality-profiles` profile. No default key is supplied, and startup fails closed when missing or shorter than 32 characters.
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
> **German TRaSH profile note (observed behavior):** The referenced official `[German] HD/UHD Bluray + WEB` profiles use `German DL` (`+11000`), `German` (`+10000`), and `minFormatScore: 0` (German + original audio preferred, English not strictly required, DE/EN single-language fallback, and **no automatic upgrades** because `upgrade.allowed: false`). Review upstream TRaSH docs before changing scores or enabling upgrades.

## Quick Local Setup (Manual Starter Skeleton)

1. Copy one of the starter templates above to `${CONFIG_DIR}/recyclarr/recyclarr.yml`.
2. Add your preferred language, quality definitions, and custom-format `trash_ids` from the official TRaSH-Guides.
3. Set `RECYCLARR_API_KEY` (or `RECYCLARR_API_KEY_FILE`) plus `RADARR_API_KEY` / `SONARR_API_KEY` locally in `0600` `.env` (never commit real keys or filled YAML configs to Git).
4. Start the server, preview before syncing, and explicitly restart after editing `recyclarr.yml`:
   ```bash
   docker compose --profile quality-profiles up -d recyclarr
   docker compose --profile quality-profiles exec recyclarr recyclarr sync --preview
   ```
