"""Read-only media file integrity checking with optional ffprobe inspection."""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
from typing import Any, Optional

UTC = datetime.timezone.utc
FAR_FUTURE = datetime.datetime.max.replace(tzinfo=UTC)

MIN_EPISODE_BYTES = 15 * 1024 * 1024
MIN_MOVIE_BYTES = 50 * 1024 * 1024

RE_JUNK_SEGMENT = re.compile(
    r"(?:^|[\\/_.\-\s\[\(])(?:sample|proof|trailer|featurette|deleted[._\s\-]?scenes?)(?:$|[\\/_.\-\s\]\)])",
    re.IGNORECASE,
)
TEMP_PATH_SUBSTRINGS = ("_unpack_", "_failed_", "/incomplete/", ".part", ".tmp")


def is_junk_path(path: Optional[str]) -> bool:
    """Return True for sample, trailer, featurette, temp, or partial media paths."""
    if not path:
        return True
    raw = str(path)
    low = raw.lower()
    if any(tok in low for tok in TEMP_PATH_SUBSTRINGS):
        return True
    return bool(RE_JUNK_SEGMENT.search(raw))


def probe_media_file(path: str, *, timeout: float = 8.0) -> Optional[dict[str, Any]]:
    """Inspect duration and stream metadata via ffprobe (read-only)."""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe_bin,
                "-v", "error",
                "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,duration",
                "-of", "json",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def validate_video_file(
    path: str,
    media_type: str = "tv",
    expected_runtime_min: Optional[int] = None,
    *,
    is_special: bool = False,
    min_movie_bytes: int = MIN_MOVIE_BYTES,
    min_episode_bytes: int = MIN_EPISODE_BYTES,
    require_ffprobe: bool = False,
) -> tuple[bool, str]:
    """Validate file presence, size floor, video stream metadata, and minimum duration.

    Set ``require_ffprobe=True`` to fail closed if ffprobe is not installed.
    """
    if not path or is_junk_path(path):
        return False, "junk_or_temp_path"
    try:
        if not os.path.isfile(path):
            return False, "missing_file"
        size = os.path.getsize(path)
    except OSError as exc:
        return False, f"stat_error:{exc}"

    min_bytes = min_movie_bytes if media_type == "movie" else min_episode_bytes
    if size < min_bytes:
        return False, f"too_small({size}<{min_bytes})"

    if not shutil.which("ffprobe"):
        if require_ffprobe:
            return False, "ffprobe_missing"
        return True, "ffprobe_unavailable_skipped"

    probe = probe_media_file(path)
    if not probe:
        return False, "ffprobe_failed"

    streams = probe.get("streams") or []
    video_streams = [
        s for s in streams
        if isinstance(s, dict)
        and str(s.get("codec_type", "")).lower() == "video"
        and int(s.get("width") or 0) > 0
        and int(s.get("height") or 0) > 0
    ]
    if not video_streams:
        return False, "no_valid_video_stream"

    duration = 0.0
    fmt = probe.get("format") or {}
    for raw_dur in [fmt.get("duration")] + [s.get("duration") for s in video_streams]:
        try:
            if raw_dur is not None:
                duration = max(duration, float(raw_dur))
        except (TypeError, ValueError):
            continue
    if duration <= 0.0:
        return False, "zero_duration"

    exp_min = float(expected_runtime_min or 0)
    if media_type == "movie":
        min_sec = 300.0
        if exp_min >= 30.0:
            min_sec = max(300.0, exp_min * 60.0 * 0.25)
    else:
        if is_special:
            min_sec = 90.0
        elif 0.0 < exp_min < 15.0:
            min_sec = max(20.0, exp_min * 60.0 * 0.35)
        elif exp_min >= 15.0:
            min_sec = max(120.0, exp_min * 60.0 * 0.20)
        else:
            min_sec = 90.0

    if duration < min_sec:
        return False, f"truncated_duration({duration:.1f}s<{min_sec:.0f}s)"
    return True, f"ok({duration:.1f}s)"


def parse_iso_date(date_str: Optional[str]) -> datetime.datetime:
    """Parse ISO-8601 date strings (including trailing Z) to timezone-aware UTC datetime."""
    if not date_str:
        return FAR_FUTURE
    try:
        parsed = datetime.datetime.fromisoformat(str(date_str).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return FAR_FUTURE
