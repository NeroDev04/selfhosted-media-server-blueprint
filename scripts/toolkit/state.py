"""Atomic JSON state persistence with SHA-256 dirty check and fsync timing."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
from typing import Any

SLOW_FSYNC_WARN_SEC = 0.3


class JsonStore:
    """Loads and atomically persists JSON state files, writing only on change."""

    def __init__(self, *, mode: int = 0o600, slow_fsync_warn_sec: float = SLOW_FSYNC_WARN_SEC) -> None:
        self._hashes: dict[str, str] = {}
        self._lock = threading.Lock()
        self.mode = mode
        self.slow_fsync_warn_sec = slow_fsync_warn_sec
        self.warnings: list[str] = []

    def load(self, filepath: str, default: Any) -> Any:
        try:
            if not os.path.exists(filepath):
                return default
            with open(filepath, encoding="utf-8") as fh:
                return json.load(fh)
        except json.JSONDecodeError as exc:
            backup = f"{filepath}.corrupt.{int(time.time())}"
            self.warnings.append(f"Corrupt JSON detected at {filepath} ({exc}); backed up to {backup}")
            try:
                shutil.copy2(filepath, backup)
            except OSError:
                pass
            return default
        except OSError as exc:
            self.warnings.append(f"Failed reading {filepath}: {exc}")
            return default

    def save(self, filepath: str, data: Any, *, force: bool = False) -> bool:
        """Atomically write JSON (temp file + fsync + os.replace). Returns True if written."""
        content = json.dumps(data, indent=2, ensure_ascii=False, default=str).encode("utf-8")
        digest = hashlib.sha256(content).hexdigest()
        with self._lock:
            if not force and self._hashes.get(filepath) == digest:
                return False
            directory = os.path.dirname(filepath) or "."
            os.makedirs(directory, exist_ok=True)
            tmp_path = ""
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=directory,
                    prefix=f".{os.path.basename(filepath)}.tmp-",
                    delete=False,
                ) as tmp:
                    tmp_path = tmp.name
                    started = time.monotonic()
                    tmp.write(content)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                elapsed = time.monotonic() - started
                if elapsed > self.slow_fsync_warn_sec:
                    self.warnings.append(
                        f"Slow fsync ({elapsed:.2f}s) writing {filepath}; check storage health."
                    )
                os.chmod(tmp_path, self.mode)
                os.replace(tmp_path, filepath)
                os.chmod(filepath, self.mode)
                self._hashes[filepath] = digest
                return True
            except Exception:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                raise
