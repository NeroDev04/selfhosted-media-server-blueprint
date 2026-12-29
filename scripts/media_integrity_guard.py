#!/usr/bin/env python3
"""Lightweight opt-in EBML / file-size integrity guard (Python stdlib only).

Design properties:
  - Pure Python standard library, low I/O footprint (<= 128 KiB header read +
    targeted 16-byte seeks).
  - No full-file scan, no ffprobe, no transcoding, zero automatic deletions.
  - Ambiguous headers (unknown segment size, >128 KiB header, missing Cues,
    non-MKV/misnamed MP4, trailing bytes, secondary SeekHead >64 KiB) are
    reported as ``unclear`` (exit 0) and are never treated as confirmed defects.
  - Webhook alerts are opt-in and reuse Blueprint's ``NOTIFY_WEBHOOK_URL`` and
    ``NOTIFY_FORMAT`` (``generic`` default, ``discord`` opt-in) conventions with
    strict URL validation, no redirects, secret redaction, and safe mentions.

Subcommands:
  check-file <path> [--expected-size N | --source PATH] [--json]
  pre-import <dir_or_file> [--min-age-sec N] [--env-file PATH] [--json] [--alert] [--dry-run]
  post-import [--target PATH] [--source PATH] [--expected-size N] [--env-file PATH] [--json] [--alert] [--dry-run]
  check-events [--radarr-log PATH] [--sonarr-log PATH] [--journal-file PATH]
               [--since-minutes N] [--state PATH] [--env-file PATH] [--json] [--alert] [--dry-run]
  watch --state PATH [--env-file PATH] [--pre-dirs PATH...]
        [--radarr-log PATH] [--sonarr-log PATH]
        [--sab-events-log PATH] [--radarr-post-log PATH] [--sonarr-post-log PATH]
        [--radarr-xml PATH] [--sonarr-xml PATH]
        [--radarr-url URL] [--sonarr-url URL] [--journal-file PATH]
        [--since-minutes N] [--min-age-sec N] [--json] [--alert] [--dry-run]
"""

from __future__ import annotations

import argparse
import dataclasses
import fcntl
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Optional
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

EBML_MAGIC = b"\x1a\x45\xdf\xa3"
SEGMENT_ID = 0x18538067
SEEKHEAD_ID = 0x114D9B74
SEEK_ID = 0x4DBB
SEEK_ENTRY_ID = 0x53AB
SEEK_POSITION_ID = 0x53AC
INFO_ID = 0x1549A966
TRACKS_ID = 0x1654AE6B
CUES_ID = 0x1C53BB6B
TAGS_ID = 0x1254C367
CHAPTERS_ID = 0x1043A770
ATTACHMENTS_ID = 0x1941A469
CLUSTER_ID = 0x1F43B675

TRACKED_SEEK_IDS = {
    INFO_ID: "Info",
    TRACKS_ID: "Tracks",
    CUES_ID: "Cues",
    TAGS_ID: "Tags",
    CHAPTERS_ID: "Chapters",
    ATTACHMENTS_ID: "Attachments",
    SEEKHEAD_ID: "SeekHead",
}

MAX_HEADER_READ = 128 * 1024
MAX_SECONDARY_SEEKHEAD_READ = 64 * 1024
MKV_EXTS = {".mkv", ".webm", ".mka"}
SKIP_PREFIXES = (".", "_UNPACK_", "_FAILED_")
SKIP_SUFFIXES = (".part", ".tmp", ".partial")
JUNK_SEG_RE = re.compile(
    r"(?:^|[\\/._\-\s\[(])(?:sample|proof|trailer|featurette)(?:$|[\\/._\-\s\]\)])",
    re.IGNORECASE,
)

OOM_KILL_RE = re.compile(
    r"oom-kill:.*oom_memcg=(?P<memcg>[^,\s]+).*task=(?P<task>[^,\s]+),pid=(?P<pid>\d+)",
    re.IGNORECASE,
)
OOM_KILL_SIMPLE_RE = re.compile(
    r"oom-kill:.*task=(?P<task>[^,\s]+),pid=(?P<pid>\d+)",
    re.IGNORECASE,
)
OOM_KILLED_LINE_RE = re.compile(
    r"Memory cgroup out of memory:\s*Killed process\s+(?P<pid>\d+)\s+\((?P<task>[^)]+)\)",
    re.IGNORECASE,
)
DOCKER_ID_RE = re.compile(r"docker-([0-9a-f]{12,64})\.scope", re.IGNORECASE)
WATCHED_OOM_TASKS = {"radarr", "sonarr", "sabnzbd", "ffmpeg", "ffprobe", "jellyfin"}
WATCHED_CONTAINERS = {"radarr", "sonarr", "sabnzbd", "jellyfin"}

SECRET_RE = re.compile(
    r"(?i)(https?://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\S+"
    r"|(/api/webhooks/\d+/)[^\s?/'\"#]+"
    r"|Bearer\s+[A-Za-z0-9._\-+/=]+"
    r"|(?:api_?key|apikey|token|password|secret|access_token|key)=[^&\s\"'`,;]+)"
)
USERINFO_URL_RE = re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@")

EXIT_OK = 0
EXIT_EVENTS = 1
EXIT_TRUNCATED = 2
WEBHOOK_SOURCE = "media-integrity-guard"

MAX_PENDING_ALERTS = 50
MAX_PENDING_ALERT_ATTEMPTS = 10
PENDING_ALERT_BACKOFF_BASE_SEC = 60.0
PENDING_ALERT_BACKOFF_MAX_SEC = 3600.0
PENDING_ALERT_MAX_AGE_SEC = 7 * 86400.0


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail closed on HTTP redirects so webhook payloads are never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


@dataclasses.dataclass
class FileFinding:
    path: str
    status: str  # "ok" | "truncated" | "unclear"
    reasons: list[str]
    file_size: int = 0
    expected_size: Optional[int] = None
    segment_end: Optional[int] = None
    missing_bytes: Optional[int] = None
    seek_checks: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _sanitize_text(text: str) -> str:
    cleaned = USERINFO_URL_RE.sub(r"\1[REDACTED]@", str(text))
    return SECRET_RE.sub("[REDACTED]", cleaned)


def _validate_http_url(url: str) -> bool:
    """Allow only http/https URLs with a hostname and no embedded credentials."""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return False
    return True


def _load_notify_config_from_env_file(env_file: Optional[str]) -> tuple[str, str]:
    """Read ONLY NOTIFY_WEBHOOK_URL and NOTIFY_FORMAT into memory (never mutates os.environ)."""
    webhook = (os.getenv("NOTIFY_WEBHOOK_URL") or "").strip()
    fmt = (os.getenv("NOTIFY_FORMAT") or "").strip()
    if (webhook and fmt) or not env_file or not os.path.isfile(env_file):
        return webhook, (fmt or "generic").lower()
    found: dict[str, str] = {}
    try:
        with open(env_file, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k in ("NOTIFY_WEBHOOK_URL", "NOTIFY_FORMAT"):
                    found[k] = v.strip().strip('"').strip("'")
    except OSError:
        return webhook, (fmt or "generic").lower()
    resolved_url = (webhook or found.get("NOTIFY_WEBHOOK_URL") or "").strip()
    resolved_fmt = (fmt or found.get("NOTIFY_FORMAT") or "generic").strip().lower()
    return resolved_url, (resolved_fmt if resolved_fmt in ("generic", "discord") else "generic")


def _load_discord_card_style(env_file: Optional[str]) -> str:
    """Read optional DISCORD_CARD_STYLE ('modern' default or 'classic') safely."""
    raw = (os.getenv("DISCORD_CARD_STYLE") or "").strip().lower()
    if not raw and env_file and os.path.isfile(env_file):
        try:
            with open(env_file, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    if k.strip() == "DISCORD_CARD_STYLE":
                        raw = v.strip().strip('"').strip("'").lower()
                        break
        except OSError:
            raw = ""
    return raw if raw in ("modern", "classic") else "modern"


def _build_webhook_payload(
    title: str,
    lines: list[str],
    *,
    severity: str = "warn",
    notify_format: str = "generic",
    card_style: str = "modern",
) -> dict[str, Any]:
    """Build either Blueprint generic JSON webhook payload or Discord embed payload."""
    try:
        from toolkit.notify import build_payload as _toolkit_build_payload

        return _toolkit_build_payload(
            title,
            lines,
            severity=severity,
            notify_format=notify_format,
            source=WEBHOOK_SOURCE,
            card_style=card_style,
        )
    except Exception:  # noqa: BLE001
        pass

    clean_title = _sanitize_text(title)
    clean_lines = [_sanitize_text(line) for line in lines]
    if notify_format.lower() == "discord":
        if card_style == "classic":
            color_map = {"ok": 0x22C55E, "info": 0x22C5DC, "warn": 0xF59E0B, "error": 0xEF4444}
            default_col = 0x8B95A5
        else:
            color_map = {"ok": 0x25C58C, "info": 0x22C5DC, "warn": 0xF89544, "error": 0xF05264}
            default_col = 0x8292A8
        return {
            "embeds": [
                {
                    "title": clean_title[:256],
                    "description": "\n".join(clean_lines)[:3800],
                    "color": color_map.get(severity.lower(), default_col),
                    "footer": {"text": "Media Integrity Guard (no auto-delete)"},
                }
            ],
            "allowed_mentions": {"parse": []},
        }
    return {
        "source": WEBHOOK_SOURCE,
        "severity": severity.lower(),
        "title": clean_title,
        "lines": clean_lines,
    }


def _read_ebml_id(buf: memoryview | bytes, pos: int) -> tuple[Optional[int], int]:
    """Read a 1..4 byte EBML element ID (leading marker bit stays part of the ID)."""
    n = len(buf)
    if pos >= n:
        return None, pos
    first = buf[pos]
    if first == 0:
        return None, pos
    length = 0
    mask = 0x80
    while length < 4:
        if first & mask:
            length += 1
            break
        mask >>= 1
        length += 1
    else:
        return None, pos
    if pos + length > n:
        return None, pos
    val = 0
    for i in range(length):
        val = (val << 8) | buf[pos + i]
    return val, pos + length


def _read_vint_size(buf: memoryview | bytes, pos: int) -> tuple[Optional[int], bool, int]:
    """Read an EBML VINT size -> ``(value_or_None_if_unknown, is_unknown, next_pos)``."""
    n = len(buf)
    if pos >= n:
        return None, False, pos
    first = buf[pos]
    if first == 0:
        return None, False, pos
    length = 0
    mask = 0x80
    while length < 8:
        if first & mask:
            length += 1
            break
        mask >>= 1
        length += 1
    else:
        return None, False, pos
    if pos + length > n:
        return None, False, pos
    val = first & (mask - 1)
    all_ones = val == (mask - 1)
    for i in range(1, length):
        b = buf[pos + i]
        val = (val << 8) | b
        if b != 0xFF:
            all_ones = False
    return (None if all_ones else val), all_ones, pos + length


def _parse_seekhead_entries(buf: bytes, start: int, end: int) -> list[tuple[int, int]]:
    """Return list of ``(element_id, relative_position_in_segment)`` tuples."""
    entries: list[tuple[int, int]] = []
    pos = start
    limit = min(end, len(buf))
    while pos < limit:
        eid, next_pos = _read_ebml_id(buf, pos)
        if eid is None or next_pos >= limit:
            break
        esize, is_unk, data_pos = _read_vint_size(buf, next_pos)
        if is_unk or esize is None:
            break
        elem_end = data_pos + esize
        if elem_end > limit:
            break
        if eid == SEEK_ID:
            s_id: Optional[int] = None
            s_pos: Optional[int] = None
            p = data_pos
            while p < elem_end:
                cid, cp = _read_ebml_id(buf, p)
                if cid is None or cp >= elem_end:
                    break
                csize, c_unk, cdata = _read_vint_size(buf, cp)
                if c_unk or csize is None or cdata + csize > elem_end:
                    break
                raw = buf[cdata : cdata + csize]
                if cid == SEEK_ENTRY_ID and 1 <= len(raw) <= 4:
                    s_id = int.from_bytes(raw, "big")
                elif cid == SEEK_POSITION_ID and 0 <= len(raw) <= 8:
                    s_pos = int.from_bytes(raw, "big")
                p = cdata + csize
            if s_id is not None and s_pos is not None:
                entries.append((s_id, s_pos))
        pos = elem_end
    return entries


def _encode_id_bytes(eid: int) -> bytes:
    if eid <= 0xFF:
        return bytes([eid])
    if eid <= 0xFFFF:
        return eid.to_bytes(2, "big")
    if eid <= 0xFFFFFF:
        return eid.to_bytes(3, "big")
    return eid.to_bytes(4, "big")


def check_mkv_file(
    path: str,
    *,
    expected_size: Optional[int] = None,
    max_header_read: int = MAX_HEADER_READ,
) -> FileFinding:
    """Validate one MKV/WebM/MKA file with a bounded header read and targeted 16-byte seeks."""
    reasons: list[str] = []
    seek_checks: list[dict[str, Any]] = []
    try:
        st = os.stat(path)
    except OSError as exc:
        return FileFinding(path=path, status="unclear", reasons=[f"stat_error:{_sanitize_text(str(exc))}"])

    if not os.path.isfile(path):
        return FileFinding(path=path, status="unclear", reasons=["not_a_regular_file"], file_size=st.st_size)

    file_size = st.st_size
    truncated = False
    unclear = False
    segment_end: Optional[int] = None
    missing_bytes: Optional[int] = None

    if expected_size is not None and expected_size >= 0:
        if file_size < expected_size:
            truncated = True
            missing_bytes = expected_size - file_size
            reasons.append(f"size_shorter_than_expected({file_size}<{expected_size},missing={missing_bytes})")
        elif file_size > expected_size:
            unclear = True
            reasons.append(f"size_larger_than_expected({file_size}>{expected_size})")

    try:
        with open(path, "rb") as fh:
            head = fh.read(min(max_header_read, max(file_size, 0)))
            if len(head) < 4:
                return FileFinding(
                    path=path,
                    status="truncated" if truncated else "unclear",
                    reasons=reasons + ["file_too_short_for_ebml"],
                    file_size=file_size,
                    expected_size=expected_size,
                    missing_bytes=missing_bytes,
                )

            if head[:4] != EBML_MAGIC:
                reasons.append("non_mkv_mp4_ftyp" if head[4:8] == b"ftyp" else "non_ebml_header")
                return FileFinding(
                    path=path,
                    status="truncated" if truncated else "unclear",
                    reasons=reasons,
                    file_size=file_size,
                    expected_size=expected_size,
                    missing_bytes=missing_bytes,
                )

            eid, next_pos = _read_ebml_id(head, 0)
            ebml_size, ebml_unk, ebml_data = _read_vint_size(head, next_pos)
            if eid != 0x1A45DFA3 or ebml_unk or ebml_size is None:
                return FileFinding(
                    path=path,
                    status="truncated" if truncated else "unclear",
                    reasons=reasons + ["invalid_ebml_header_size"],
                    file_size=file_size,
                    expected_size=expected_size,
                    missing_bytes=missing_bytes,
                )
            seg_off = ebml_data + ebml_size
            if seg_off >= len(head):
                return FileFinding(
                    path=path,
                    status="truncated" if truncated else "unclear",
                    reasons=reasons + ["header_exceeds_read_window"],
                    file_size=file_size,
                    expected_size=expected_size,
                    missing_bytes=missing_bytes,
                )

            seg_id, seg_next = _read_ebml_id(head, seg_off)
            if seg_id != SEGMENT_ID:
                return FileFinding(
                    path=path,
                    status="truncated" if truncated else "unclear",
                    reasons=reasons + [f"missing_segment_element(got={seg_id})"],
                    file_size=file_size,
                    expected_size=expected_size,
                    missing_bytes=missing_bytes,
                )

            seg_size, seg_unk, seg_data_off = _read_vint_size(head, seg_next)
            if seg_unk or seg_size is None:
                unclear = True
                reasons.append("unknown_segment_size")
            else:
                segment_end = seg_data_off + seg_size
                if segment_end > file_size:
                    truncated = True
                    diff = segment_end - file_size
                    missing_bytes = max(missing_bytes or 0, diff)
                    reasons.append(f"segment_past_eof(segment_end={segment_end},file_size={file_size},missing={diff})")
                elif segment_end < file_size:
                    unclear = True
                    reasons.append(f"trailing_bytes_after_segment(extra={file_size - segment_end})")

            pos = seg_data_off
            header_limit = len(head)
            seek_entries: list[tuple[int, int]] = []
            has_cues_entry = False
            saw_cluster = False
            header_truncated_at_window = False
            secondary_seekheads: list[int] = []

            while pos < header_limit:
                cid, cp = _read_ebml_id(head, pos)
                if cid is None:
                    break
                if cid == CLUSTER_ID:
                    saw_cluster = True
                    break
                if cp >= header_limit:
                    header_truncated_at_window = True
                    break
                csize, c_unk, cdata = _read_vint_size(head, cp)
                if c_unk or csize is None:
                    if cid == SEEKHEAD_ID:
                        unclear = True
                        reasons.append("unknown_seekhead_size")
                    break
                cend = cdata + csize
                if cend > header_limit:
                    header_truncated_at_window = True
                    break
                if cid == SEEKHEAD_ID:
                    seek_entries.extend(_parse_seekhead_entries(head, cdata, cend))
                elif cid == CUES_ID:
                    has_cues_entry = True
                pos = cend

            if header_truncated_at_window and not saw_cluster and not seek_entries:
                unclear = True
                reasons.append("header_exceeds_read_window")

            seen_refs: set[tuple[int, int]] = set()
            for target_id, rel_pos in seek_entries:
                if target_id not in TRACKED_SEEK_IDS:
                    continue
                if (target_id, rel_pos) in seen_refs:
                    continue
                seen_refs.add((target_id, rel_pos))
                abs_pos = seg_data_off + rel_pos
                name = TRACKED_SEEK_IDS[target_id]
                if target_id == CUES_ID:
                    has_cues_entry = True
                entry_info: dict[str, Any] = {"element": name, "abs_pos": abs_pos}
                if abs_pos >= file_size:
                    truncated = True
                    diff = abs_pos - file_size
                    missing_bytes = max(missing_bytes or 0, diff)
                    entry_info["result"] = "past_eof"
                    reasons.append(f"{name.lower()}_past_eof(abs_pos={abs_pos},file_size={file_size})")
                    seek_checks.append(entry_info)
                    continue

                if target_id == SEEKHEAD_ID:
                    secondary_seekheads.append(abs_pos)
                    entry_info["result"] = "in_file_secondary_seekhead"
                    seek_checks.append(entry_info)
                    continue

                fh.seek(abs_pos)
                peek = fh.read(16)
                expected_magic = _encode_id_bytes(target_id)
                if not peek.startswith(expected_magic):
                    truncated = True
                    entry_info["result"] = "magic_mismatch"
                    entry_info["got_hex"] = peek[:4].hex()
                    reasons.append(f"{name.lower()}_magic_mismatch(abs_pos={abs_pos},got={peek[:4].hex()})")
                else:
                    entry_info["result"] = "ok"
                seek_checks.append(entry_info)

            for sh_pos in secondary_seekheads[:4]:
                fh.seek(sh_pos)
                sh_head = fh.read(16)
                sh_id, sh_next = _read_ebml_id(sh_head, 0)
                if sh_id != SEEKHEAD_ID:
                    unclear = True
                    reasons.append(f"secondary_seekhead_invalid(abs_pos={sh_pos})")
                    continue
                sh_size, sh_unk, sh_data_rel = _read_vint_size(sh_head, sh_next)
                if sh_unk or sh_size is None or sh_size > MAX_SECONDARY_SEEKHEAD_READ:
                    unclear = True
                    reasons.append(f"secondary_seekhead_exceeds_limit(size={sh_size})")
                    continue
                fh.seek(sh_pos + sh_data_rel)
                sh_buf = fh.read(sh_size)
                for tid, t_rel in _parse_seekhead_entries(sh_buf, 0, len(sh_buf)):
                    if tid not in TRACKED_SEEK_IDS:
                        continue
                    t_abs = seg_data_off + t_rel
                    t_name = TRACKED_SEEK_IDS[tid]
                    if tid == CUES_ID:
                        has_cues_entry = True
                    if t_abs >= file_size:
                        truncated = True
                        missing_bytes = max(missing_bytes or 0, t_abs - file_size)
                        reasons.append(f"secondary_{t_name.lower()}_past_eof(abs_pos={t_abs},file_size={file_size})")
                        seek_checks.append({"element": t_name, "abs_pos": t_abs, "result": "past_eof"})
                    elif tid == CUES_ID:
                        fh.seek(t_abs)
                        if not fh.read(4).startswith(_encode_id_bytes(CUES_ID)):
                            truncated = True
                            reasons.append(f"secondary_cues_magic_mismatch(abs_pos={t_abs})")
                            seek_checks.append({"element": "Cues", "abs_pos": t_abs, "result": "magic_mismatch"})
                        else:
                            seek_checks.append({"element": "Cues", "abs_pos": t_abs, "result": "ok"})

            if not has_cues_entry and not truncated:
                unclear = True
                reasons.append("cues_missing_in_header")

    except OSError as exc:
        return FileFinding(
            path=path,
            status="truncated" if truncated else "unclear",
            reasons=reasons + [f"io_error:{_sanitize_text(str(exc))}"],
            file_size=file_size,
            expected_size=expected_size,
            segment_end=segment_end,
            missing_bytes=missing_bytes,
            seek_checks=seek_checks,
        )

    status = "truncated" if truncated else ("unclear" if unclear else "ok")
    return FileFinding(
        path=path,
        status=status,
        reasons=reasons,
        file_size=file_size,
        expected_size=expected_size,
        segment_end=segment_end,
        missing_bytes=missing_bytes,
        seek_checks=seek_checks,
    )


def _iter_target_mkvs(target: str, *, min_age_sec: float = 0.0) -> list[str]:
    """Enumerate regular non-symlink MKV/WebM/MKA files, skipping samples and temp files."""
    now = time.time()
    if os.path.islink(target):
        return []
    if os.path.isfile(target):
        if Path(target).suffix.lower() not in MKV_EXTS:
            return []
        if min_age_sec > 0:
            try:
                if now - os.stat(target, follow_symlinks=False).st_mtime < min_age_sec:
                    return []
            except OSError:
                return []
        return [target]
    if not os.path.isdir(target):
        return []
    results: list[str] = []
    for root, dirs, files in os.walk(target, followlinks=False):
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(SKIP_PREFIXES)
            and d.lower() != "proof"
            and not os.path.islink(os.path.join(root, d))
        )
        for name in sorted(files):
            if name.startswith(SKIP_PREFIXES) or name.lower().endswith(SKIP_SUFFIXES):
                continue
            if JUNK_SEG_RE.search(name):
                continue
            if Path(name).suffix.lower() not in MKV_EXTS:
                continue
            full = os.path.join(root, name)
            if os.path.islink(full):
                continue
            if min_age_sec > 0:
                try:
                    if now - os.stat(full, follow_symlinks=False).st_mtime < min_age_sec:
                        continue
                except OSError:
                    continue
            results.append(full)
    return results


def _resolve_expected_size(source: Optional[str], expected_size: Optional[int]) -> Optional[int]:
    if expected_size is not None:
        return expected_size
    if source and os.path.isfile(source):
        try:
            return os.path.getsize(source)
        except OSError:
            return None
    return None


def _load_json_state(path: Optional[str]) -> dict[str, Any]:
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_json_state(path: Optional[str], state: dict[str, Any]) -> None:
    if not path:
        return
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=f".{os.path.basename(abs_path)}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(state, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, abs_path)
        tmp_path = ""
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _pending_retry_backoff_sec(attempts: int) -> float:
    return min(
        PENDING_ALERT_BACKOFF_MAX_SEC,
        PENDING_ALERT_BACKOFF_BASE_SEC * (2 ** max(0, int(attempts) - 1)),
    )


def _alert_digest_key(kind: str, identifier: str) -> str:
    digest = hashlib.sha256(f"{kind}:{identifier}".encode("utf-8", errors="replace")).hexdigest()[:24]
    return f"{kind}:{digest}"


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _cap_pending_alerts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(items) <= MAX_PENDING_ALERTS:
        return items
    # Preserve urgent alerts over notices, then newest first_seen.
    ranked = sorted(items, key=lambda e: (bool(e.get("urgent")), float(e.get("first_seen") or 0.0)), reverse=True)
    kept_keys = {e["key"] for e in ranked[:MAX_PENDING_ALERTS]}
    return [e for e in items if e["key"] in kept_keys]


def _normalize_pending_alerts(raw: Any, now: float) -> tuple[list[dict[str, Any]], int]:
    """Validate, deduplicate, expire, and bound persisted pending alerts."""
    if not isinstance(raw, list):
        return [], 0
    seen: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    dropped = 0
    for entry in raw:
        if not isinstance(entry, dict):
            dropped += 1
            continue
        key = _sanitize_text(str(entry.get("key") or "")).strip()[:128]
        kind = _sanitize_text(str(entry.get("kind") or "")).strip()[:32]
        line = _sanitize_text(str(entry.get("line") or "")).strip()[:260]
        if not key or not kind or not line or key in seen:
            if key not in seen:
                dropped += 1
            continue
        raw_attempts = entry.get("attempts")
        if not _is_finite_number(raw_attempts):
            attempts = 0
        else:
            try:
                attempts = max(0, int(float(raw_attempts)))
            except (TypeError, ValueError, OverflowError):
                attempts = 0
        first_seen = float(entry["first_seen"]) if _is_finite_number(entry.get("first_seen")) else float(now)
        next_retry_at = float(entry["next_retry_at"]) if _is_finite_number(entry.get("next_retry_at")) else float(now)
        if attempts >= MAX_PENDING_ALERT_ATTEMPTS:
            dropped += 1
            continue
        if (float(now) - first_seen) > PENDING_ALERT_MAX_AGE_SEC:
            dropped += 1
            continue
        seen.add(key)
        cleaned.append(
            {
                "key": key,
                "kind": kind,
                "urgent": bool(entry.get("urgent")),
                "line": line,
                "first_seen": first_seen,
                "attempts": attempts,
                "next_retry_at": next_retry_at,
            }
        )
    capped = _cap_pending_alerts(cleaned)
    dropped += max(0, len(cleaned) - len(capped))
    return capped, dropped


def _build_pending_alert_items(
    *,
    pre_issues: list[FileFinding],
    post_issues: list[FileFinding],
    hook_events: list[dict[str, Any]],
    import_conflicts: list[dict[str, Any]],
    oom_kills: list[dict[str, Any]],
    now: float,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for f in pre_issues:
        reasons = ", ".join(f.reasons)
        line = _sanitize_text(f"- Pre-import `{os.path.basename(f.path)}` [{f.status}]: {reasons}")[:260]
        key = _alert_digest_key("pre_issue", f"{f.path}|{f.status}|{reasons}")
        items.append({"key": key, "kind": "pre_issue", "urgent": f.status == "truncated", "line": line, "first_seen": now, "attempts": 0, "next_retry_at": now})
    for f in post_issues:
        reasons = ", ".join(f.reasons)
        line = _sanitize_text(f"- Post-import `{os.path.basename(f.path)}` [{f.status}]: {reasons}")[:260]
        key = _alert_digest_key("post_issue", f"{f.path}|{f.status}|{reasons}")
        items.append({"key": key, "kind": "post_issue", "urgent": f.status == "truncated", "line": line, "first_seen": now, "attempts": 0, "next_retry_at": now})
    for ev in hook_events:
        lbl = str(ev.get("stage") or ev.get("app") or "hook")
        name = os.path.basename(str(ev.get("path") or ev.get("target") or ev.get("job") or ""))
        rs = _sanitize_text(str(ev.get("reasons") or ev.get("reason") or ""))[:140]
        status = str(ev.get("status") or "")
        line = _sanitize_text(f"- Hook `{lbl}` `{name}` [{status}]: {rs}")[:260]
        key = _alert_digest_key("hook_event", f"{lbl}|{name}|{status}|{rs}")
        items.append({"key": key, "kind": "hook_event", "urgent": status == "truncated", "line": line, "first_seen": now, "attempts": 0, "next_retry_at": now})
    for c in import_conflicts:
        src = str(c.get("source") or "")
        cline = str(c.get("line") or "")
        line = _sanitize_text(f"- Import conflict ({src}): `{cline[:140]}`")[:260]
        key = _alert_digest_key("import_conflict", f"{src}|{cline}")
        items.append({"key": key, "kind": "import_conflict", "urgent": True, "line": line, "first_seen": now, "attempts": 0, "next_retry_at": now})
    for o in oom_kills:
        raw_task = str(o.get("raw_task") or o.get("task") or "").lower()
        pid = int(o.get("pid") or 0)
        line = _sanitize_text(f"- OOM kill `{o.get('task')}` (PID {pid}, {o.get('timestamp')})")[:260]
        key = f"oom_kill:{raw_task}:{pid}"[:128]
        items.append({"key": key, "kind": "oom_kill", "urgent": True, "line": line, "first_seen": now, "attempts": 0, "next_retry_at": now})
    return items


def _merge_pending_alerts(existing: list[dict[str, Any]], new_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_key = {e["key"]: e for e in existing}
    merged = list(existing)
    for item in new_items:
        # Keep existing entry (preserves first_seen/attempts/backoff) so re-detection never resets retry budget.
        if item["key"] in by_key:
            continue
        by_key[item["key"]] = item
        merged.append(item)
    return _cap_pending_alerts(merged)


def _format_pending_alert_message(due_items: list[dict[str, Any]]) -> tuple[str, list[str], bool]:
    ordered = sorted(due_items, key=lambda e: (not bool(e.get("urgent")), float(e.get("first_seen") or 0.0)))
    urgent = any(bool(e.get("urgent")) for e in ordered)
    lines = [str(e["line"]) for e in ordered[:8]]
    extra = len(ordered) - len(lines)
    if extra > 0:
        lines.append(f"- ... (+{extra} more pending integrity alert(s))")
    title = "Media integrity / OOM alert" if urgent else "Notice: unclear MKV header"
    return title, lines, urgent


def _extract_conflicts_from_lines(source_name: str, lines: list[str]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for i, raw in enumerate(lines):
        if "DestinationAlreadyExistsException" in raw:
            ctx = ""
            if i >= 2 and "Couldn't import" in lines[i - 2]:
                ctx = lines[i - 2].strip()
            elif i >= 1 and "Couldn't import" in lines[i - 1]:
                ctx = lines[i - 1].strip()
            ev: dict[str, Any] = {
                "kind": "import_conflict",
                "source": source_name,
                "line": _sanitize_text(raw.strip())[:260],
            }
            if ctx:
                ev["context"] = _sanitize_text(ctx)[:180]
            events.append(ev)
    return events


def scan_arr_conflicts(log_path: str, *, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    """Read only new bytes of a Radarr/Sonarr log, including rotated ``.0.txt`` tails."""
    if not log_path or not os.path.isfile(log_path):
        return [], offset
    size = os.path.getsize(log_path)
    events: list[dict[str, Any]] = []
    if size < offset:
        p = Path(log_path)
        rotated = p.with_name(f"{p.stem}.0{p.suffix}")
        if rotated.is_file() and rotated.stat().st_size > offset:
            with open(rotated, "r", encoding="utf-8", errors="replace") as rfh:
                rfh.seek(offset)
                events.extend(_extract_conflicts_from_lines(rotated.name, rfh.readlines()))
        offset = 0
    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
        fh.seek(offset)
        events.extend(_extract_conflicts_from_lines(os.path.basename(log_path), fh.readlines()))
        new_offset = fh.tell()
    return events, new_offset


def _docker_container_name_for_memcg(memcg: str) -> Optional[str]:
    """Resolve Docker container name only when a python OOM kill occurs."""
    m = DOCKER_ID_RE.search(memcg or "")
    if not m:
        return None
    cid_prefix = m.group(1).lower()
    try:
        proc = subprocess.run(
            ["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        for line in proc.stdout.splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[0].lower().startswith(cid_prefix):
                return parts[1].strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def parse_oom_lines(lines: list[str], *, resolve_container: bool = True) -> list[dict[str, Any]]:
    """Extract relevant container OOM kills and deduplicate paired kernel lines per task:pid."""
    events: list[dict[str, Any]] = []
    seen_task_pid: set[str] = set()
    for line in lines:
        pid_str: Optional[str] = None
        task: Optional[str] = None
        memcg = ""

        m_killed = OOM_KILLED_LINE_RE.search(line)
        if m_killed:
            pid_str, task = m_killed.group("pid"), m_killed.group("task")
        else:
            m_oom = OOM_KILL_RE.search(line)
            if m_oom:
                memcg, task, pid_str = m_oom.group("memcg"), m_oom.group("task"), m_oom.group("pid")
            else:
                m_simple = OOM_KILL_SIMPLE_RE.search(line)
                if m_simple:
                    task, pid_str = m_simple.group("task"), m_simple.group("pid")

        if not pid_str or not task:
            continue

        matched_label = task
        task_low = task.lower()
        if task_low not in WATCHED_OOM_TASKS:
            if resolve_container and task_low.startswith("python") and memcg:
                cname = _docker_container_name_for_memcg(memcg)
                if cname and cname.lower() in WATCHED_CONTAINERS:
                    matched_label = f"{cname}/{task}"
                else:
                    continue
            else:
                continue

        dedup_key = f"{task_low}:{pid_str}"
        if dedup_key in seen_task_pid:
            continue
        seen_task_pid.add(dedup_key)
        ts = line.split(" ", 1)[0]
        events.append(
            {
                "kind": "oom_kill",
                "task": matched_label,
                "raw_task": task,
                "pid": int(pid_str),
                "timestamp": ts,
                "line": _sanitize_text(line.strip())[:260],
            }
        )
    return events


def _collect_events_with_state(
    *,
    radarr_log: Optional[str] = None,
    sonarr_log: Optional[str] = None,
    journal_file: Optional[str] = None,
    since_minutes: int = 15,
    state: Optional[dict[str, Any]] = None,
    state_path: Optional[str] = None,
    dry_run: bool = False,
    seed_existing_logs: bool = False,
    persist: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    base_state = state if state is not None else _load_json_state(state_path)
    offsets = base_state.get("log_offsets", {}) if isinstance(base_state.get("log_offsets"), dict) else {}
    seen_oom_keys = set(base_state.get("seen_oom_keys", [])) if isinstance(base_state.get("seen_oom_keys"), list) else set()

    conflicts: list[dict[str, Any]] = []
    new_offsets = dict(offsets)
    for key, lp in (("radarr", radarr_log), ("sonarr", sonarr_log)):
        if not lp:
            continue
        if seed_existing_logs and key not in offsets and os.path.isfile(lp):
            new_offsets[key] = os.path.getsize(lp)
            continue
        ev, new_off = scan_arr_conflicts(lp, offset=int(offsets.get(key, 0) or 0))
        conflicts.extend(ev)
        new_offsets[key] = new_off

    journal_lines: list[str] = []
    journal_error: Optional[str] = None
    if journal_file:
        try:
            with open(journal_file, "r", encoding="utf-8", errors="replace") as fh:
                journal_lines = fh.readlines()
        except OSError as exc:
            journal_error = _sanitize_text(str(exc))
    else:
        try:
            proc = subprocess.run(
                ["journalctl", "-k", "--no-pager", "-o", "short-iso", "--since", f"-{max(1, int(since_minutes))}m"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                journal_lines = proc.stdout.splitlines()
            else:
                journal_error = _sanitize_text((proc.stderr or f"journalctl_exit_{proc.returncode}").strip())[:200]
        except (OSError, subprocess.SubprocessError) as exc:
            journal_error = _sanitize_text(str(exc))

    raw_ooms = parse_oom_lines(journal_lines)
    ooms = []
    for ev in raw_ooms:
        dedup = f"{ev['raw_task'].lower()}:{ev['pid']}"
        if dedup not in seen_oom_keys:
            ooms.append(ev)
            seen_oom_keys.add(dedup)

    new_seen_oom = sorted(seen_oom_keys)[-500:]
    if persist and state_path and not dry_run:
        updated = dict(base_state)
        updated["log_offsets"] = new_offsets
        updated["seen_oom_keys"] = new_seen_oom
        updated["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _save_json_state(state_path, updated)

    return (
        {
            "import_conflicts": conflicts,
            "oom_kills": ooms,
            "journal_error": journal_error,
        },
        new_offsets,
        new_seen_oom,
    )


def collect_events(
    *,
    radarr_log: Optional[str] = None,
    sonarr_log: Optional[str] = None,
    journal_file: Optional[str] = None,
    since_minutes: int = 15,
    state_path: Optional[str] = None,
    dry_run: bool = False,
    seed_existing_logs: bool = False,
    persist: bool = True,
) -> dict[str, Any]:
    res, _offsets, _seen = _collect_events_with_state(
        radarr_log=radarr_log,
        sonarr_log=sonarr_log,
        journal_file=journal_file,
        since_minutes=since_minutes,
        state_path=state_path,
        dry_run=dry_run,
        seed_existing_logs=seed_existing_logs,
        persist=persist,
    )
    return res


def _arr_api_get(base_url: str, cfg_xml: str, path: str, timeout: float = 10.0) -> Any:
    if not _validate_http_url(base_url):
        raise RuntimeError("invalid_arr_url")
    api_key = ET.parse(cfg_xml).getroot().findtext("ApiKey")
    if not api_key:
        raise RuntimeError("missing ApiKey")
    req = urllib.request.Request(f"{base_url.rstrip('/')}{path}", headers={"X-Api-Key": api_key})
    opener = urllib.request.build_opener(_NoRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _check_new_arr_imports(
    app: str,
    base_url: Optional[str],
    cfg_xml: Optional[str],
    last_id: Optional[int],
    *,
    min_age_sec: float = 5.0,
) -> tuple[list[FileFinding], Optional[int], Optional[str]]:
    """Inspect only new ``downloadFolderImported`` history entries (never full-library scan)."""
    if not base_url or not cfg_xml or not os.path.isfile(cfg_xml):
        return [], last_id, None
    try:
        hist = _arr_api_get(base_url, cfg_xml, "/api/v3/history?page=1&pageSize=25&sortKey=id&sortDirection=descending")
        records = hist.get("records") if isinstance(hist, dict) else []
    except Exception as exc:  # noqa: BLE001
        return [], last_id, _sanitize_text(str(exc))[:180]

    if not isinstance(records, list):
        return [], last_id, None
    max_id = max((int(r.get("id") or 0) for r in records if isinstance(r, dict)), default=0)
    if last_id is None:
        # First run: seed cursor only so historical entries do not alert.
        return [], max_id, None

    findings: list[FileFinding] = []
    new_max = last_id
    now = time.time()
    for rec in sorted(records, key=lambda r: int(r.get("id") or 0)):
        rid = int(rec.get("id") or 0)
        if rid <= last_id:
            continue
        if rec.get("eventType") != "downloadFolderImported":
            new_max = max(new_max, rid)
            continue

        target_path: Optional[str] = None
        expected_size: Optional[int] = None
        try:
            if app == "radarr":
                movie_id = rec.get("movieId")
                if movie_id:
                    m = _arr_api_get(base_url, cfg_xml, f"/api/v3/movie/{int(movie_id)}")
                    mf = m.get("movieFile") if isinstance(m, dict) else None
                    if isinstance(mf, dict):
                        target_path = mf.get("path")
                        if mf.get("size") is not None:
                            expected_size = int(mf["size"])
            else:
                ep_id = rec.get("episodeId")
                if ep_id:
                    ep = _arr_api_get(base_url, cfg_xml, f"/api/v3/episode/{int(ep_id)}")
                    ef_id = ep.get("episodeFileId") if isinstance(ep, dict) else None
                    if ef_id:
                        ef = _arr_api_get(base_url, cfg_xml, f"/api/v3/episodefile/{int(ef_id)}")
                        if isinstance(ef, dict):
                            target_path = ef.get("path")
                            if ef.get("size") is not None:
                                expected_size = int(ef["size"])
        except Exception as exc:  # noqa: BLE001
            # Fail closed: do not advance the cursor past a failed API lookup.
            return findings, new_max, _sanitize_text(str(exc))[:180]

        if target_path and Path(target_path).suffix.lower() in MKV_EXTS and os.path.isfile(target_path):
            try:
                if min_age_sec > 0 and now - os.stat(target_path).st_mtime < min_age_sec:
                    # File may still be flushing; re-check on the next run.
                    return findings, new_max, None
            except OSError:
                pass
            findings.append(check_mkv_file(target_path, expected_size=expected_size))
        new_max = max(new_max, rid)
    return findings, new_max, None


def send_webhook_alert(
    title: str,
    lines: list[str],
    *,
    severity: str = "error",
    dry_run: bool = False,
    env_file: Optional[str] = None,
) -> bool:
    """Send an optional generic or Discord webhook alert without logging secrets."""
    webhook_url, notify_format = _load_notify_config_from_env_file(env_file)
    if dry_run or not webhook_url or not _validate_http_url(webhook_url):
        return False
    card_style = _load_discord_card_style(env_file)
    payload = _build_webhook_payload(title, lines, severity=severity, notify_format=notify_format, card_style=card_style)
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": f"{WEBHOOK_SOURCE}/1.0"},
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=8) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, http.client.HTTPException):
        return False


def _env_post_import_paths() -> tuple[Optional[str], Optional[str], Optional[str]]:
    event_type = os.getenv("radarr_eventtype") or os.getenv("sonarr_eventtype") or None
    target = os.getenv("radarr_moviefile_path") or os.getenv("sonarr_episodefile_path") or None
    source = os.getenv("radarr_moviefile_sourcepath") or os.getenv("sonarr_episodefile_sourcepath") or None
    return event_type, target, source


def _scan_hook_jsonl(
    log_path: Optional[str],
    offset: int,
    *,
    seed_existing: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Tail new JSONL hook events (full EBML check runs only on newly imported MKVs)."""
    if not log_path or not os.path.isfile(log_path):
        return [], offset
    size = os.path.getsize(log_path)
    if seed_existing:
        return [], size
    if size < offset:
        offset = 0  # Log rotation
    events: list[dict[str, Any]] = []
    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
        fh.seek(offset)
        lines = fh.readlines()
        new_offset = fh.tell()
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events, new_offset


def run_watch(args: argparse.Namespace, *, now: Optional[float] = None) -> int:
    curr_now = time.time() if now is None else float(now)
    state_path = os.path.abspath(args.state)
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    lock_path = os.path.join(os.path.dirname(state_path), "guard.lock")
    with open(lock_path, "w", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"skipped": "lock_busy"}, ensure_ascii=False))
            return EXIT_OK

        state = _load_json_state(state_path)
        is_first_run = not bool(state)
        pending_alerts, dropped_pending = _normalize_pending_alerts(state.get("pending_alerts"), curr_now)
        pre_checked: dict[str, str] = (
            dict(state.get("pre_checked", {})) if isinstance(state.get("pre_checked"), dict) else {}
        )
        jsonl_offsets: dict[str, int] = (
            {str(k): int(v) for k, v in state.get("jsonl_offsets", {}).items()}
            if isinstance(state.get("jsonl_offsets"), dict)
            else {}
        )

        # 1) Pre-import: check only new or modified MKV files in configured staging directories
        pre_findings: list[FileFinding] = []
        active_pre_paths: set[str] = set()
        for pre_dir in args.pre_dirs:
            for fp in _iter_target_mkvs(pre_dir, min_age_sec=args.min_age_sec):
                active_pre_paths.add(fp)
                try:
                    st = os.stat(fp, follow_symlinks=False)
                    sig = f"{st.st_size}:{st.st_mtime_ns}"
                except OSError:
                    continue
                if pre_checked.get(fp) == sig:
                    continue
                finding = check_mkv_file(fp)
                pre_findings.append(finding)
                pre_checked[fp] = sig
        pre_checked = {k: v for k, v in pre_checked.items() if k in active_pre_paths or os.path.exists(k)}

        # 1b) Synchronously written JSONL events from optional SABnzbd/Radarr/Sonarr hooks
        hook_events: list[dict[str, Any]] = []
        hook_post_checked: list[FileFinding] = []
        new_jsonl_offsets = dict(jsonl_offsets)
        checked_post_paths: set[str] = set()
        for key, jpath in (
            ("sab_hook", args.sab_events_log),
            ("radarr_post", args.radarr_post_log),
            ("sonarr_post", args.sonarr_post_log),
        ):
            if not jpath:
                continue
            seed = is_first_run or key not in jsonl_offsets
            evs, new_off = _scan_hook_jsonl(jpath, int(jsonl_offsets.get(key, 0) or 0), seed_existing=seed)
            new_jsonl_offsets[key] = new_off
            for ev in evs:
                ev_status = str(ev.get("status") or "")
                if key == "sab_hook":
                    if ev_status != "ok":
                        hook_events.append(ev)
                else:
                    target = str(ev.get("target") or "")
                    if ev_status != "ok":
                        hook_events.append(ev)
                    if (
                        target
                        and Path(target).suffix.lower() in MKV_EXTS
                        and os.path.isfile(target)
                        and not os.path.islink(target)
                        and target not in checked_post_paths
                    ):
                        src_sz = ev.get("source_size")
                        exp_sz = int(src_sz) if isinstance(src_sz, int) and src_sz > 0 else None
                        checked_post_paths.add(target)
                        hook_post_checked.append(check_mkv_file(target, expected_size=exp_sz))

        # 2) Post-import: check only new downloadFolderImported events from Radarr/Sonarr APIs
        post_findings: list[FileFinding] = []
        arr_errors: dict[str, Optional[str]] = {}
        rad_last = state.get("last_radarr_history_id")
        son_last = state.get("last_sonarr_history_id")

        rad_f, rad_new, rad_err = _check_new_arr_imports(
            "radarr",
            args.radarr_url,
            args.radarr_xml,
            None if rad_last is None else int(rad_last),
            min_age_sec=5.0,
        )
        post_findings.extend(f for f in rad_f if f.path not in checked_post_paths)
        arr_errors["radarr"] = rad_err

        son_f, son_new, son_err = _check_new_arr_imports(
            "sonarr",
            args.sonarr_url,
            args.sonarr_xml,
            None if son_last is None else int(son_last),
            min_age_sec=5.0,
        )
        post_findings.extend(f for f in son_f if f.path not in checked_post_paths)
        arr_errors["sonarr"] = son_err
        post_findings.extend(hook_post_checked)

        # 3) Events: import conflicts and container OOM kills (seed existing logs on first run;
        # persist atomically together with cursors and bounded pending_alerts below).
        events, new_log_offsets, new_seen_oom = _collect_events_with_state(
            radarr_log=args.radarr_log,
            sonarr_log=args.sonarr_log,
            journal_file=args.journal_file,
            since_minutes=args.since_minutes,
            state=state,
            state_path=state_path,
            dry_run=args.dry_run,
            seed_existing_logs=is_first_run,
            persist=False,
        )

        pre_issues = [f for f in pre_findings if f.status != "ok"]
        post_issues = [f for f in post_findings if f.status != "ok"]
        has_truncated = (
            any(f.status == "truncated" for f in pre_issues + post_issues)
            or any(ev.get("status") == "truncated" for ev in hook_events)
        )
        has_alert = bool(pre_issues or post_issues or hook_events or events["import_conflicts"] or events["oom_kills"])

        def _persist_watch_state(pending_list: list[dict[str, Any]]) -> None:
            merged = dict(state)
            merged["pre_checked"] = pre_checked
            merged["jsonl_offsets"] = new_jsonl_offsets
            merged["log_offsets"] = new_log_offsets
            merged["seen_oom_keys"] = new_seen_oom
            if rad_new is not None:
                merged["last_radarr_history_id"] = rad_new
            if son_new is not None:
                merged["last_sonarr_history_id"] = son_new
            merged["pending_alerts"] = pending_list
            merged["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(curr_now))
            _save_json_state(state_path, merged)

        payload: dict[str, Any] = {
            "stage": "watch",
            "initialized": is_first_run,
            "pre_checked_new": len(pre_findings),
            "post_checked_new": len(post_findings),
            "pre_issues": [f.to_dict() for f in pre_issues],
            "post_issues": [f.to_dict() for f in post_issues],
            "hook_events": hook_events,
            "import_conflicts": events["import_conflicts"],
            "oom_kills": events["oom_kills"],
            "journal_error": events["journal_error"],
            "arr_errors": {k: v for k, v in arr_errors.items() if v},
        }
        if dropped_pending > 0:
            payload["dropped_expired_alerts"] = dropped_pending

        if args.dry_run:
            payload["pending_alerts_count"] = len(pending_alerts)
        elif not args.alert:
            _persist_watch_state(pending_alerts)
            payload["pending_alerts_count"] = len(pending_alerts)
        else:
            webhook_url, _notify_fmt = _load_notify_config_from_env_file(args.env_file)
            if not webhook_url or not _validate_http_url(webhook_url):
                _persist_watch_state(pending_alerts)
                if has_alert or pending_alerts:
                    payload["alert_sent"] = False
                    payload["alert_skipped"] = "webhook_not_configured"
                payload["pending_alerts_count"] = len(pending_alerts)
            else:
                if has_alert:
                    new_alert_items = _build_pending_alert_items(
                        pre_issues=pre_issues,
                        post_issues=post_issues,
                        hook_events=hook_events,
                        import_conflicts=events["import_conflicts"],
                        oom_kills=events["oom_kills"],
                        now=curr_now,
                    )
                    pending_alerts = _merge_pending_alerts(pending_alerts, new_alert_items)
                due_items = [it for it in pending_alerts if float(it.get("next_retry_at") or 0.0) <= curr_now]
                if not due_items:
                    _persist_watch_state(pending_alerts)
                    payload["pending_alerts_count"] = len(pending_alerts)
                else:
                    ordered_due = sorted(
                        due_items,
                        key=lambda e: (not bool(e.get("urgent")), float(e.get("first_seen") or 0.0)),
                    )
                    # Send at most 8 detailed alerts per POST so overflow items stay queued without losing details.
                    batch = ordered_due[:8]
                    overflow = ordered_due[8:]
                    batch_keys = {it["key"] for it in batch}
                    for it in batch:
                        it["attempts"] = int(it.get("attempts") or 0) + 1
                        it["next_retry_at"] = curr_now + _pending_retry_backoff_sec(it["attempts"])
                    for it in overflow:
                        it["next_retry_at"] = max(float(it.get("next_retry_at") or 0.0), curr_now + PENDING_ALERT_BACKOFF_BASE_SEC)
                    # Persist reserved retry slots & updated cursors BEFORE HTTP POST (crash-safe anti-flood).
                    _persist_watch_state(pending_alerts)
                    title, lines, urgent = _format_pending_alert_message(batch)
                    if overflow:
                        lines.append(f"- ... (+{len(overflow)} more pending alert(s) queued for next cycle)")
                    sent_ok = send_webhook_alert(
                        title,
                        lines,
                        severity="error" if urgent else "warn",
                        dry_run=False,
                        env_file=args.env_file,
                    )
                    payload["alert_sent"] = sent_ok
                    if sent_ok:
                        pending_alerts = [it for it in pending_alerts if it["key"] not in batch_keys]
                        _persist_watch_state(pending_alerts)
                    else:
                        payload["alert_retry_queued"] = True
                    payload["pending_alerts_count"] = len(pending_alerts)

        print(json.dumps(payload, indent=2, ensure_ascii=False))
        if has_truncated:
            return EXIT_TRUNCATED
        if events["import_conflicts"] or events["oom_kills"]:
            return EXIT_EVENTS
        return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Lightweight opt-in EBML / import integrity guard")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check-file", help="Validate a single MKV/WebM/MKA file")
    c.add_argument("path")
    c.add_argument("--expected-size", type=int, default=None)
    c.add_argument("--source", default=None)
    c.add_argument("--json", action="store_true")

    pre = sub.add_parser("pre-import", help="Validate staging directory or file before import (never deletes)")
    pre.add_argument("target")
    pre.add_argument("--min-age-sec", type=float, default=0.0)
    pre.add_argument("--env-file", default=None)
    pre.add_argument("--json", action="store_true")
    pre.add_argument("--alert", action="store_true")
    pre.add_argument("--dry-run", action="store_true")

    post = sub.add_parser("post-import", help="Validate imported file and copy size (never deletes)")
    post.add_argument("--target", default=None)
    post.add_argument("--source", default=None)
    post.add_argument("--expected-size", type=int, default=None)
    post.add_argument("--env-file", default=None)
    post.add_argument("--json", action="store_true")
    post.add_argument("--alert", action="store_true")
    post.add_argument("--dry-run", action="store_true")

    ev = sub.add_parser("check-events", help="Scan OOM kills and DestinationAlreadyExistsException entries")
    ev.add_argument("--radarr-log", default=None)
    ev.add_argument("--sonarr-log", default=None)
    ev.add_argument("--journal-file", default=None)
    ev.add_argument("--since-minutes", type=int, default=15)
    ev.add_argument("--state", default=None)
    ev.add_argument("--env-file", default=None)
    ev.add_argument("--json", action="store_true")
    ev.add_argument("--alert", action="store_true")
    ev.add_argument("--dry-run", action="store_true")

    w = sub.add_parser("watch", help="Combined host run: pre-import, post-import, hook logs, OOM & conflicts")
    w.add_argument("--state", required=True)
    w.add_argument("--env-file", default=None)
    w.add_argument("--pre-dirs", nargs="*", default=[])
    w.add_argument("--radarr-log", default=None)
    w.add_argument("--sonarr-log", default=None)
    w.add_argument("--sab-events-log", default=None)
    w.add_argument("--radarr-post-log", default=None)
    w.add_argument("--sonarr-post-log", default=None)
    w.add_argument("--radarr-xml", default=None)
    w.add_argument("--sonarr-xml", default=None)
    w.add_argument("--radarr-url", default=None)
    w.add_argument("--sonarr-url", default=None)
    w.add_argument("--journal-file", default=None)
    w.add_argument("--since-minutes", type=int, default=15)
    w.add_argument("--min-age-sec", type=float, default=10.0)
    w.add_argument("--json", action="store_true")
    w.add_argument("--alert", action="store_true")
    w.add_argument("--dry-run", action="store_true")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cmd == "check-file":
        exp = _resolve_expected_size(args.source, args.expected_size)
        res = check_mkv_file(args.path, expected_size=exp)
        print(json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return EXIT_TRUNCATED if res.status == "truncated" else EXIT_OK

    if args.cmd == "pre-import":
        files = _iter_target_mkvs(args.target, min_age_sec=args.min_age_sec)
        findings = [check_mkv_file(fp) for fp in files]
        truncated = [f for f in findings if f.status == "truncated"]
        unclear = [f for f in findings if f.status == "unclear"]
        payload: dict[str, Any] = {
            "stage": "pre-import",
            "checked": len(findings),
            "truncated": len(truncated),
            "unclear": len(unclear),
            "findings": [f.to_dict() for f in findings],
        }
        if args.alert and (truncated or unclear):
            lines = [
                f"- `{os.path.basename(f.path)}` [{f.status}]: {', '.join(f.reasons)}"
                for f in (truncated + unclear)[:10]
            ]
            payload["alert_sent"] = send_webhook_alert(
                "Pre-import integrity warning" if not truncated else "Pre-import BLOCKED: truncated MKV",
                lines,
                severity="error" if truncated else "warn",
                dry_run=args.dry_run,
                env_file=args.env_file,
            )
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return EXIT_TRUNCATED if truncated else EXIT_OK

    if args.cmd == "post-import":
        event_type, env_target, env_source = _env_post_import_paths()
        if event_type and event_type.lower() == "test" and not args.target:
            print(json.dumps({"stage": "post-import", "status": "ok", "test": True}, indent=2, ensure_ascii=False))
            return EXIT_OK
        target = args.target or env_target
        source = args.source or env_source
        if not target:
            print(
                json.dumps(
                    {"stage": "post-import", "status": "unclear", "reasons": ["no_target_path"]},
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return EXIT_OK
        exp = _resolve_expected_size(source, args.expected_size)
        res = check_mkv_file(target, expected_size=exp)
        payload = {"stage": "post-import", **res.to_dict()}
        if args.alert and res.status != "ok":
            payload["alert_sent"] = send_webhook_alert(
                "Post-import integrity failure" if res.status == "truncated" else "Post-import unclear MKV header",
                [f"`{target}`", f"Status: `{res.status}`", f"Reasons: {', '.join(res.reasons)}"],
                severity="error" if res.status == "truncated" else "warn",
                dry_run=args.dry_run,
                env_file=args.env_file,
            )
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return EXIT_TRUNCATED if res.status == "truncated" else EXIT_OK

    if args.cmd == "check-events":
        res = collect_events(
            radarr_log=args.radarr_log,
            sonarr_log=args.sonarr_log,
            journal_file=args.journal_file,
            since_minutes=args.since_minutes,
            state_path=args.state,
            dry_run=args.dry_run,
        )
        has_alert = bool(res["import_conflicts"] or res["oom_kills"])
        if args.alert and has_alert:
            lines = []
            for c in res["import_conflicts"][:5]:
                lines.append(f"- Import conflict ({c['source']}): `{c['line'][:160]}`")
            for o in res["oom_kills"][:5]:
                lines.append(f"- OOM kill `{o['task']}` (PID {o['pid']}, {o['timestamp']})")
            res["alert_sent"] = send_webhook_alert(
                "Import / OOM alert detected",
                lines,
                severity="error",
                dry_run=args.dry_run,
                env_file=args.env_file,
            )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return EXIT_EVENTS if has_alert else EXIT_OK

    if args.cmd == "watch":
        return run_watch(args)

    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
