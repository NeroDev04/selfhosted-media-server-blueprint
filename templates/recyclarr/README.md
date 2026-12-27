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
> **Recyclarr v9.x note:** CLI subcommands (`sync --preview`, `list`, `config create`) talk to `recyclarr serve`. Run `docker compose --profile quality-profiles up -d recyclarr && docker compose --profile quality-profiles exec recyclarr recyclarr sync --preview` (or run `recyclarr serve` temporarily in a one-off container before executing `recyclarr sync --preview`). Only Recyclarr major version `9.x` is supported (fail-closed otherwise).

## Quick Local Setup (Manual Starter Skeleton)

1. Copy one of the starter templates above to `${CONFIG_DIR}/recyclarr/recyclarr.yml`.
2. Add your preferred language, quality definitions, and custom-format `trash_ids` from the official TRaSH-Guides.
3. Supply API keys locally via environment variables (never commit real keys or filled YAML configs to Git).
4. Preview before syncing (Recyclarr 9.x requires the explicit `recyclarr` executable in one-off runs):
   ```bash
   docker compose --profile quality-profiles run --rm recyclarr recyclarr sync --preview
   ```
