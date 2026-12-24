#!/usr/bin/env python3
"""Read-only media library organization and integrity audit tool.

Strictly for inspecting own/lawfully obtained media directories:
  - NEVER deletes, renames, or moves any file.
  - Reports junk/temp paths, normalized title groupings (potential duplicates),
    episode markers, and optional ffprobe integrity checks.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import sys
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from toolkit.media_check import is_junk_path, validate_video_file  # noqa: E402
from toolkit.media_titles import normalize_title, season_episode_from_text  # noqa: E402
from toolkit.storage import VIDEO_EXTENSIONS  # noqa: E402


def audit_media_tree(
    root: Path,
    *,
    media_type: str = "movie",
    probe: bool = False,
    min_movie_bytes: int = 50 * 1024 * 1024,
    min_episode_bytes: int = 15 * 1024 * 1024,
    require_ffprobe: bool = False,
) -> dict[str, Any]:
    if not root.is_dir():
        raise FileNotFoundError(f"Media root does not exist or is not a directory: {root}")

    scanned = 0
    junk_files: list[str] = []
    invalid_files: list[dict[str, str]] = []
    title_buckets: dict[str, list[str]] = defaultdict(list)

    for dirpath, _dirnames, filenames in os.walk(root):
        for fname in sorted(filenames):
            full = os.path.join(dirpath, fname)
            rel = os.path.relpath(full, root)
            if not fname.lower().endswith(VIDEO_EXTENSIONS):
                continue
            scanned += 1
            if is_junk_path(rel):
                junk_files.append(rel)
                continue
            norm = normalize_title(fname)
            se = season_episode_from_text(fname)
            if media_type == "tv" and se is not None:
                key = f"{norm}|s{se[0]:02d}e{se[1]:02d}"
            else:
                key = norm
            if key:
                title_buckets[key].append(rel)
            if probe:
                valid, reason = validate_video_file(
                    full,
                    media_type=media_type,
                    min_movie_bytes=min_movie_bytes,
                    min_episode_bytes=min_episode_bytes,
                    require_ffprobe=require_ffprobe,
                )
                if not valid:
                    invalid_files.append({"path": rel, "reason": reason})

    duplicates = {k: v for k, v in sorted(title_buckets.items()) if len(v) > 1}
    return {
        "root": str(root),
        "media_type": media_type,
        "read_only": True,
        "scanned_videos": scanned,
        "junk_or_temp_files": junk_files,
        "potential_duplicates": duplicates,
        "integrity_issues": invalid_files,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only own-media audit (never modifies files).")
    parser.add_argument("media_root", type=Path, help="Path to local media directory to inspect.")
    parser.add_argument("--type", choices=("movie", "tv"), default="movie", dest="media_type")
    parser.add_argument("--probe", action="store_true", help="Run file-size and optional ffprobe integrity checks.")
    parser.add_argument("--require-ffprobe", action="store_true", help="Fail closed if ffprobe is not installed.")
    parser.add_argument("--min-movie-bytes", type=int, default=50 * 1024 * 1024)
    parser.add_argument("--min-episode-bytes", type=int, default=15 * 1024 * 1024)
    args = parser.parse_args(argv)

    result = audit_media_tree(
        args.media_root,
        media_type=args.media_type,
        probe=args.probe,
        min_movie_bytes=args.min_movie_bytes,
        min_episode_bytes=args.min_episode_bytes,
        require_ffprobe=args.require_ffprobe,
    )
    print(json.dumps(result, indent=2))
    has_issues = bool(result["junk_or_temp_files"] or result["integrity_issues"])
    return 1 if has_issues else 0


if __name__ == "__main__":
    sys.exit(main())
