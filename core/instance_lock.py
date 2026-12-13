"""Cross-platform single-instance lock."""

from __future__ import annotations

import os
from pathlib import Path


class InstanceLock:
    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._handle = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            self._handle = True
        else:
            import fcntl
            self._handle = open(self.lock_path, "a+", encoding="utf-8")
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def release(self) -> None:
        if os.name == "nt":
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                pass
        elif self._handle:
            import fcntl
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            self._handle.close()
