# Maintainerr Conservative Reference Schema (`--profile retention`)

This directory contains **documentation-only reference material** for Maintainerr (`3.34.0`). Nothing here is automatically imported or applied by `scripts/bootstrap_stack.py` or `scripts/install.py`.

- [conservative-rule-reference.example.json](conservative-rule-reference.example.json) — anonymized template showing conservative starting flags (`arrAction` preview/unmonitor first, `deleteAfterDays: 7`, `forceSeerr: false`, `visibleOnHome: 0`, `visibleOnRecommended: 0`, `listExclusions: true`, `keepLogsForMonths: 6`, generic protection tags `["keep", "favorite", "protected"]`).
- Media stays mounted read-only (`/data/media:ro,rslave`).
- Enable `MEDIA_SYNC_ENABLE_MAINTAINERR_GUARD=true` (opt-in, default `false`) if you want `media-sync` to honor Maintainerr `3.34.0` global and group exclusions alongside Jellyfin favorites and protection tags.

See [SERVICE_SETUP.md](../../SERVICE_SETUP.md) (Deutsch: [SERVICE_SETUP.de.md](../../SERVICE_SETUP.de.md)).
