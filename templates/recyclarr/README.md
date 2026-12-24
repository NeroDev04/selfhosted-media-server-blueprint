# Optional Recyclarr Starter Template (`--profile quality-profiles`)

This blueprint intentionally does **not** redistribute private quality profiles or third-party TRaSH-Guides YAML files. Create your own local config under `${CONFIG_DIR}/recyclarr/recyclarr.yml` using the official documentation:

- **Recyclarr documentation:** https://recyclarr.dev/
- **TRaSH-Guides (Radarr / Sonarr quality & custom formats):** https://trash-guides.info/

## Quick Local Setup

1. Copy [recyclarr.yml.example](recyclarr.yml.example) to `${CONFIG_DIR}/recyclarr/recyclarr.yml`.
2. Add your preferred language, quality definitions, and custom-format `trash_ids` from the official TRaSH-Guides.
3. Supply API keys locally via environment variables (never commit real keys or filled YAML configs to Git).
4. Preview before syncing (Recyclarr 9.x requires the explicit `recyclarr` executable in one-off runs):
   ```bash
   docker compose --profile quality-profiles run --rm recyclarr recyclarr sync --preview
   ```
