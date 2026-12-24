#!/usr/bin/env python3
"""Read-only stack and host healthcheck helper (outputs structured JSON).

Checks:
  - Optional mount canary & separate-device separation (StorageGuard)
  - Disk headroom on / and optional media directory
  - Available RAM (/proc/meminfo on Linux)
  - Optional Jellyfin /health endpoint (and optional /Sessions count with API key)
  - Optional arbitrary HTTP endpoints (--check-url URL)
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from toolkit.http_client import HttpClient, sanitize_url  # noqa: E402
from toolkit.media_server_checks import count_active_streams  # noqa: E402
from toolkit.storage import StorageGuard, disk_free_bytes  # noqa: E402


def read_mem_available_mib(meminfo_path: Path = Path("/proc/meminfo")) -> int | None:
    try:
        for line in meminfo_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def run_healthcheck(
    *,
    data_dir: str = "",
    media_dir: str = "",
    canary_name: str = ".mount_ok",
    require_separate_device: bool = True,
    min_root_free_gib: int = 5,
    min_mem_mib: int = 256,
    jellyfin_url: str = "",
    jellyfin_api_key: str = "",
    extra_urls: list[str] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    ok = True

    def record(name: str, passed: bool, detail: str) -> None:
        nonlocal ok
        if not passed:
            ok = False
        checks.append({"name": name, "status": "ok" if passed else "fail", "detail": detail})

    if data_dir and media_dir:
        guard = StorageGuard(
            data_dir=data_dir,
            media_dir=media_dir,
            canary_name=canary_name,
            require_separate_device=require_separate_device,
        )
        m_ok, m_errs = guard.verify_integrity()
        record("mount_guard", m_ok, "ok" if m_ok else "; ".join(m_errs))

    root_free = disk_free_bytes("/")
    if root_free is None:
        record("disk_root", False, "unreadable")
    else:
        gib = root_free / (1024 ** 3)
        record("disk_root", gib >= min_root_free_gib, f"{gib:.1f} GiB free (min {min_root_free_gib} GiB)")

    mem_mib = read_mem_available_mib()
    if mem_mib is not None:
        record("memory", mem_mib >= min_mem_mib, f"{mem_mib} MiB available (min {min_mem_mib} MiB)")
    else:
        checks.append({"name": "memory", "status": "skip", "detail": "/proc/meminfo unavailable"})

    client = HttpClient(user_agent="mediaserver-healthcheck/1.0")
    if jellyfin_url:
        base = jellyfin_url.rstrip("/")
        status, _, err = client.request("GET", f"{base}/health", timeout=timeout, max_retries=0)
        detail = f"HTTP {status}" if status == 200 else (err or f"HTTP {status}")
        record("jellyfin_health", status == 200, detail)
        if jellyfin_api_key:
            s_status, payload, s_err = client.request(
                "GET",
                f"{base}/Sessions",
                headers={"Authorization": f'MediaBrowser Token="{jellyfin_api_key}"', "X-Emby-Token": jellyfin_api_key},
                timeout=timeout,
                max_retries=0,
            )
            if s_status == 200 and s_err is None:
                try:
                    active = count_active_streams(payload)
                    record("jellyfin_sessions", True, f"{active} active playback session(s)")
                except ValueError as exc:
                    record("jellyfin_sessions", False, str(exc))
            else:
                record("jellyfin_sessions", False, s_err or f"HTTP {s_status}")

    for idx, url in enumerate(extra_urls or [], start=1):
        status, _, err = client.request("GET", url, timeout=timeout, max_retries=0)
        passed = status is not None and 200 <= status < 400
        record(f"http_{idx}", passed, f"{sanitize_url(url)} -> HTTP {status}" if err is None else err)

    return {"ok": ok, "checks": checks}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only media server healthcheck.")
    parser.add_argument("--data-dir", default=os.getenv("DATA_ROOT", ""))
    parser.add_argument("--media-dir", default=os.getenv("MEDIA_DIR", ""))
    parser.add_argument("--canary-name", default=os.getenv("MOUNT_GUARD_CANARY_NAME", ".mount_ok"))
    parser.add_argument("--allow-same-device", action="store_true")
    parser.add_argument("--min-root-free-gib", type=int, default=5)
    parser.add_argument("--min-mem-mib", type=int, default=256)
    parser.add_argument("--jellyfin-url", default=os.getenv("JELLYFIN_URL", ""))
    parser.add_argument("--check-url", action="append", default=[])
    parser.add_argument("--timeout", type=float, default=5.0)
    args = parser.parse_args(argv)

    result = run_healthcheck(
        data_dir=args.data_dir,
        media_dir=args.media_dir,
        canary_name=args.canary_name,
        require_separate_device=not args.allow_same_device,
        min_root_free_gib=args.min_root_free_gib,
        min_mem_mib=args.min_mem_mib,
        jellyfin_url=args.jellyfin_url,
        jellyfin_api_key=os.getenv("JELLYFIN_API_KEY", ""),
        extra_urls=args.check_url,
        timeout=args.timeout,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
