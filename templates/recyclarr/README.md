# Optional Recyclarr Starter Template (`--profile quality-profiles`)

This blueprint intentionally does **not** redistribute private quality profiles or third-party TRaSH-Guides YAML files. Create your own local config under `${CONFIG_DIR}/recyclarr/recyclarr.yml` using the official documentation:

- **Recyclarr documentation:** https://recyclarr.dev/
- **TRaSH-Guides (Radarr / Sonarr quality & custom formats):** https://trash-guides.info/

## Starter Skeletons (Placeholders Only)
- [recyclarr.yml.example](recyclarr.yml.example) — combined minimal skeleton.
- [radarr-hd-bluray-web.yml.example](radarr-hd-bluray-web.yml.example) — neutral Radarr HD-1080p starter profile (no bundled TRaSH IDs or language rules).
- [sonarr-hd-bluray-web.yml.example](sonarr-hd-bluray-web.yml.example) — neutral Sonarr HD-1080p starter profile (no bundled TRaSH IDs or language rules).

## Quick Local Setup

1. Copy one of the starter templates above to `${CONFIG_DIR}/recyclarr/recyclarr.yml`.
2. Add your preferred language, quality definitions, and custom-format `trash_ids` from the official TRaSH-Guides.
3. Supply API keys locally via environment variables (never commit real keys or filled YAML configs to Git).
4. Preview before syncing (Recyclarr 9.x requires the explicit `recyclarr` executable in one-off runs):
   ```bash
   docker compose --profile quality-profiles run --rm recyclarr recyclarr sync --preview
   ```
