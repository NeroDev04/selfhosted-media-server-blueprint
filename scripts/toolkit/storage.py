"""Fail-closed storage integrity guards and read-only filesystem helpers.

Intentionally contains NO file-deletion helpers.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import time
from typing import Any, Optional

VIDEO_EXTENSIONS: tuple[str, ...] = (
    ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".iso", ".vob", ".m4v", ".mov", ".wmv",
)


def path_exists_safe(path: Optional[str]) -> bool:
    """Return True conservatively on OSError so unreachable paths are not treated as missing."""
    try:
        return bool(path and os.path.exists(path))
    except OSError:
        return True


def is_dir_empty_safe(dir_path: Optional[str]) -> bool:
    try:
        if not dir_path or not os.path.exists(dir_path):
            return True
        if os.path.isdir(dir_path):
            return len(os.listdir(dir_path)) == 0
        return False
    except OSError:
        return False


def folder_has_videos(
    path: Optional[str],
    *,
    max_depth: int = 3,
    extensions: tuple[str, ...] = VIDEO_EXTENSIONS,
) -> bool:
    """Fast scan for video files using os.scandir up to max_depth levels."""
    try:
        if not path or not os.path.exists(path):
            return False
        if os.path.isfile(path):
            return path.lower().endswith(extensions)
        stack = [(path, 1)]
        while stack:
            current, depth = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if entry.is_file() and entry.name.lower().endswith(extensions):
                                return True
                            if entry.is_dir() and depth < max_depth:
                                stack.append((entry.path, depth + 1))
                        except OSError:
                            continue
            except OSError:
                continue
        return False
    except OSError:
        return False


def latest_mtime(path: str) -> float:
    """Return the newest mtime of a path and its non-symlink descendants (read-only)."""
    latest = os.lstat(path).st_mtime
    if not os.path.isdir(path) or os.path.islink(path):
        return latest
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            fpath = os.path.join(root, name)
            try:
                st = os.lstat(fpath)
                if not stat.S_ISLNK(st.st_mode):
                    latest = max(latest, st.st_mtime)
            except OSError:
                continue
    return latest


def format_bytes_gib(value_bytes: int) -> str:
    gib = value_bytes / (1024.0 ** 3)
    return f"{gib / 1024.0:.2f} TiB" if gib >= 1024.0 else f"{gib:.1f} GiB"


def disk_free_bytes(path: str) -> Optional[int]:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


class StorageGuard:
    """Verifies mount canary presence and optional separate-device separation."""

    def __init__(
        self,
        *,
        data_dir: str,
        media_dir: str,
        canary_name: str = ".mount_ok",
        require_separate_device: bool = True,
        require_data_canary: bool = True,
    ) -> None:
        self.data_dir = data_dir
        self.media_dir = media_dir
        self.canary_name = canary_name
        self.require_separate_device = require_separate_device
        self.require_data_canary = require_data_canary

    @property
    def data_canary_path(self) -> str:
        return os.path.join(self.data_dir, self.canary_name)

    @property
    def media_canary_path(self) -> str:
        return os.path.join(self.media_dir, self.canary_name)

    def verify_integrity(self) -> tuple[bool, list[str]]:
        """Fail-closed mount and canary verification (read-only)."""
        errors: list[str] = []
        try:
            if not self.data_dir or not os.path.isdir(self.data_dir):
                errors.append(f"Data directory missing or inaccessible: {self.data_dir}")
            elif not os.access(self.data_dir, os.R_OK):
                errors.append(f"Data directory not readable: {self.data_dir}")

            if not self.media_dir or not os.path.isdir(self.media_dir):
                errors.append(f"Media directory missing or inaccessible: {self.media_dir}")
            elif not os.access(self.media_dir, os.R_OK):
                errors.append(f"Media directory not readable: {self.media_dir}")

            if self.require_data_canary and self.data_dir:
                if not (os.path.isfile(self.data_canary_path) and os.access(self.data_canary_path, os.R_OK)):
                    errors.append(f"Data mount canary missing or unreadable: {self.data_canary_path}")

            if self.media_dir:
                if not (os.path.isfile(self.media_canary_path) and os.access(self.media_canary_path, os.R_OK)):
                    errors.append(f"Media mount canary missing or unreadable: {self.media_canary_path}")

            if self.require_separate_device and not errors:
                data_dev = os.stat(self.data_dir).st_dev
                media_dev = os.stat(self.media_dir).st_dev
                if not os.path.ismount(self.media_dir) and data_dev == media_dev:
                    errors.append(
                        f"Media directory ({self.media_dir}) shares device ID with data directory ({self.data_dir})"
                    )
        except OSError as exc:
            errors.append(f"Storage integrity check OSError: {type(exc).__name__}")

        return len(errors) == 0, errors

    def snapshot_identity(
        self,
        *,
        extra_paths: Optional[dict[str, str]] = None,
        max_canary_bytes: int = 128,
    ) -> tuple[dict[str, Any], list[str]]:
        """Read-only mount & canary identity snapshot (O_NOFOLLOW, never creates files)."""
        errors: list[str] = []

        def _dir_id(label: str, path: str) -> Optional[dict[str, Any]]:
            if not path:
                errors.append(f"{label}: path empty")
                return None
            try:
                lst = os.lstat(path)
                if stat.S_ISLNK(lst.st_mode):
                    errors.append(f"{label}: symlink refused ({path})")
                    return None
                if not stat.S_ISDIR(lst.st_mode):
                    errors.append(f"{label}: not a directory ({path})")
                    return None
                # Touch directory listing lightly to catch stale/disconnected mounts (EIO/ESTALE)
                with os.scandir(path) as it:
                    next(it, None)
                return {
                    "dev": int(lst.st_dev),
                    "ino": int(lst.st_ino),
                    "is_mount": bool(os.path.ismount(path)),
                }
            except OSError as exc:
                errors.append(f"{label}: I/O or stat error ({type(exc).__name__})")
                return None

        def _canary_id(label: str, path: str) -> Optional[dict[str, Any]]:
            if not path:
                errors.append(f"{label}: path empty")
                return None
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = -1
            try:
                fd = os.open(path, flags)
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    errors.append(f"{label}: canary is not a regular file ({path})")
                    return None
                with os.fdopen(fd, "rb") as fh:
                    fd = -1
                    raw = fh.read(max(1, int(max_canary_bytes)))
                return {
                    "dev": int(st.st_dev),
                    "ino": int(st.st_ino),
                    "sha256_prefix": hashlib.sha256(raw).hexdigest()[:16],
                }
            except OSError as exc:
                errors.append(f"{label}: canary unreadable or symlink ({type(exc).__name__})")
                return None
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        snap: dict[str, Any] = {
            "data_dir": _dir_id("data_dir", self.data_dir),
            "media_dir": _dir_id("media_dir", self.media_dir),
            "data_canary": _canary_id("data_canary", self.data_canary_path) if self.require_data_canary else None,
            "media_canary": _canary_id("media_canary", self.media_canary_path),
            "extra_paths": {},
        }
        for key, ep in sorted((extra_paths or {}).items()):
            if not ep:
                continue
            snap["extra_paths"][key] = _dir_id(f"extra:{key}", ep)

        if self.require_separate_device and snap["data_dir"] and snap["media_dir"]:
            if not snap["media_dir"]["is_mount"] and snap["data_dir"]["dev"] == snap["media_dir"]["dev"]:
                errors.append(
                    f"Media directory ({self.media_dir}) shares device ID with data directory ({self.data_dir})"
                )

        return snap, errors

    def jit_write_probe(self, *, write_targets: Optional[list[str]] = None) -> tuple[bool, list[str]]:
        """Explicit write+fsync probe for maintenance tooling that requires writable storage."""
        ok, errors = self.verify_integrity()
        if not ok:
            return False, errors
        targets = write_targets if write_targets is not None else [self.data_canary_path, self.media_canary_path]
        flags = os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        for canary in targets:
            fd = -1
            try:
                lst = os.lstat(canary)
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                    errors.append(f"Write probe refused non-regular canary: {canary}")
                    continue
                fd = os.open(canary, flags)
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    errors.append(f"Write probe refused non-regular canary: {canary}")
                    continue
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fd = -1
                    fh.write(f"probe {int(time.time())}\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError as exc:
                errors.append(f"Write probe failed on {canary}: {exc}")
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        return len(errors) == 0, errors
