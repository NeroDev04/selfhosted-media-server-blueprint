#!/usr/bin/env python3
"""Optional synchronous SABnzbd 5.2+ post-processing hook for EBML integrity checks.

Reuses ``media_integrity_guard.py`` as the single parser implementation:
  - Reads standard SABnzbd env vars: ``SAB_COMPLETE_DIR``, ``SAB_PP_STATUS``,
    ``SAB_FINAL_NAME``, and ``SAB_CAT``.
  - Confirmed defects (``truncated``): writes ``.media_integrity_blocked`` marker
    (never deletes media!), appends a JSONL event, and exits ``2`` (with
    ``script_can_fail = 1`` in SABnzbd, the job is marked Failed so Radarr/Sonarr
    do not import it and ``media-sync`` skips it).
  - Ambiguous headers (``unclear``) or validator errors: logs a JSONL warning and
    exits ``0`` (never blindly blocks or deletes).
  - Already-failed jobs (``SAB_PP_STATUS != "0"``): exits ``0`` so SABnzbd's
    original failure message is preserved.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Optional

DEFAULT_BLOCKED_MARKER = ".media_integrity_blocked"
DEFAULT_EVENTS_LOG = "/config/logs/integrity_guard_events.jsonl"
VALIDATOR_CANDIDATES = (
    "/usr/local/lib/integrity/media_integrity_guard.py",
    str(Path(__file__).resolve().with_name("media_integrity_guard.py")),
)

EXIT_OK = 0
EXIT_TRUNCATED = 2


def _safe_marker_name(raw: Optional[str]) -> str:
    candidate = (raw or "").strip()
    if not candidate or candidate in (".", "..") or "/" in candidate or "\\" in candidate:
        return DEFAULT_BLOCKED_MARKER
    return candidate


def _load_validator() -> Any:
    for candidate in VALIDATOR_CANDIDATES:
        if os.path.isfile(candidate):
            spec = importlib.util.spec_from_file_location("media_integrity_guard", candidate)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = mod
                spec.loader.exec_module(mod)
                return mod
    raise FileNotFoundError(f"media_integrity_guard.py not found in: {VALIDATOR_CANDIDATES}")


def _append_event(log_path: str, event: dict[str, Any]) -> None:
    try:
        abs_path = os.path.abspath(log_path)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        line = json.dumps(event, ensure_ascii=False) + "\n"
        with open(abs_path, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        # Never crash the post-processing hook due to log write failures.
        pass


def _write_blocked_marker(complete_dir: str, marker_name: str, payload: dict[str, Any]) -> Optional[str]:
    if not complete_dir:
        return None
    target_dir = complete_dir if os.path.isdir(complete_dir) else os.path.dirname(complete_dir)
    if not target_dir or not os.path.isdir(target_dir) or os.path.islink(target_dir):
        return None
    marker_path = os.path.join(target_dir, marker_name)
    tmp_path = f"{marker_path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, marker_path)
        return marker_path
    except OSError:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        return None


def run_hook(env: Optional[dict[str, str]] = None) -> int:
    e = os.environ if env is None else env
    complete_dir = (e.get("SAB_COMPLETE_DIR") or "").strip()
    pp_status = (e.get("SAB_PP_STATUS") or "0").strip()
    job_name = (e.get("SAB_FINAL_NAME") or os.path.basename(complete_dir) or "unknown").strip()
    cat = (e.get("SAB_CAT") or "").strip()
    events_log = (e.get("MEDIA_INTEGRITY_EVENTS_LOG") or DEFAULT_EVENTS_LOG).strip()
    marker_name = _safe_marker_name(e.get("MEDIA_INTEGRITY_MARKER"))
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # 1) Never mask an already-failed SABnzbd post-processing status.
    if pp_status != "0":
        print(f"Integrity-Guard skipped (SAB_PP_STATUS={pp_status})")
        return EXIT_OK

    if not complete_dir or not os.path.exists(complete_dir):
        _append_event(
            events_log,
            {
                "ts": now_iso,
                "stage": "sab_pre_import",
                "status": "unclear",
                "job": job_name,
                "cat": cat,
                "reasons": ["missing_sab_complete_dir"],
            },
        )
        print(f"Integrity-Guard WARN (unclear): SAB_COMPLETE_DIR missing ({job_name})")
        return EXIT_OK

    try:
        mig = _load_validator()
        files = mig._iter_target_mkvs(complete_dir)
        findings = [mig.check_mkv_file(fp) for fp in files]
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ")[:180]
        _append_event(
            events_log,
            {
                "ts": now_iso,
                "stage": "sab_pre_import",
                "status": "unclear",
                "job": job_name,
                "cat": cat,
                "reasons": [f"validator_error:{msg}"],
            },
        )
        print(f"Integrity-Guard WARN (validator_error): {msg}")
        return EXIT_OK

    if not findings:
        print(f"Integrity-Guard OK: 0 MKV files in '{job_name}'")
        return EXIT_OK

    truncated = [f for f in findings if f.status == "truncated"]
    unclear = [f for f in findings if f.status == "unclear"]

    if truncated:
        first = truncated[0]
        missing = first.missing_bytes
        summary_reasons = ", ".join(first.reasons)[:220]
        event: dict[str, Any] = {
            "ts": now_iso,
            "stage": "sab_pre_import",
            "status": "truncated",
            "job": job_name,
            "cat": cat,
            "path": first.path,
            "file_size": first.file_size,
            "segment_end": first.segment_end,
            "missing_bytes": missing,
            "reasons": first.reasons,
            "truncated_count": len(truncated),
        }
        marker = _write_blocked_marker(complete_dir, marker_name, event)
        if marker:
            event["marker"] = marker
        _append_event(events_log, event)
        # SABnzbd displays the last stdout line as the job history message.
        print(
            f"Integrity-Guard BLOCK (truncated): {os.path.basename(first.path)} "
            f"[missing={missing}B, {summary_reasons}]"
        )
        return EXIT_TRUNCATED

    if unclear:
        first = unclear[0]
        summary_reasons = ", ".join(first.reasons)[:220]
        _append_event(
            events_log,
            {
                "ts": now_iso,
                "stage": "sab_pre_import",
                "status": "unclear",
                "job": job_name,
                "cat": cat,
                "path": first.path,
                "file_size": first.file_size,
                "reasons": first.reasons,
                "unclear_count": len(unclear),
            },
        )
        print(
            f"Integrity-Guard WARN (unclear): {os.path.basename(first.path)} "
            f"[{summary_reasons}]"
        )
        return EXIT_OK

    print(f"Integrity-Guard OK: {len(findings)} MKV(s) checked ({job_name})")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(run_hook())
