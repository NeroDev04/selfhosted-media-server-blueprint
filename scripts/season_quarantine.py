#!/usr/bin/env python3
"""CLI helper to preview, restore, or explicitly purge quarantined season files."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from toolkit.sync_season_quarantine import (  # noqa: E402
    purge_quarantined_season,
    restore_quarantined_season,
    resume_quarantined_season,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Restore, resume, or explicitly purge quarantined season files (dry-run default).")
    parser.add_argument("--manifest", type=Path, required=True, help="Path to quarantine manifest.json.")
    parser.add_argument("--action", choices=("restore", "resume", "purge"), default="restore")
    parser.add_argument("--confirm-hash", default="", help="Required purge_plan_sha256 for --action purge --apply.")
    parser.add_argument("--apply", action="store_true", help="Execute action (restore, resume, or opted-in purge).")
    args = parser.parse_args(argv)

    if args.action == "restore":
        out = restore_quarantined_season(args.manifest, apply_actions=args.apply)
    elif args.action == "resume":
        out = resume_quarantined_season(args.manifest, apply_actions=args.apply)
    else:
        purge_ok = os.getenv("MEDIA_SYNC_SEASON_QUARANTINE_PURGE_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
        out = purge_quarantined_season(
            args.manifest,
            purge_enabled=purge_ok,
            confirm_hash=args.confirm_hash,
            apply_actions=args.apply,
        )
    print(json.dumps(out, indent=2))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
