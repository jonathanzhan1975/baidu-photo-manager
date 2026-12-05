"""Local disk cache for on-demand proxied thumbnails."""
from __future__ import annotations

import pathlib
import threading
import time


class DiskThumbnailCache:
    def __init__(
        self,
        cache_dir: pathlib.Path,
        *,
        max_files: int = 2000,
        ttl_seconds: int = 86400,
    ) -> None:
        self._dir = pathlib.Path(cache_dir)
        self._max_files = max_files
        self._ttl_seconds = ttl_seconds
        self._lock = threading.RLock()

    def _item_path(self, fs_id: int) -> pathlib.Path:
        return self._dir / f"{int(fs_id)}.bin"

    def get(self, fs_id: int) -> bytes | None:
        with self._lock:
            p = self._item_path(fs_id)
            if not p.is_file():
                return None
            age = time.time() - p.stat().st_mtime
            if age > self._ttl_seconds:
                p.unlink(missing_ok=True)
                return None
            return p.read_bytes()

    def put(self, fs_id: int, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            self._dir.mkdir(parents=True, exist_ok=True)
            self._item_path(fs_id).write_bytes(data)
            files = list(self._dir.glob("*.bin"))
            if len(files) > self._max_files:
                files.sort(key=lambda p: p.stat().st_mtime)
                for old in files[: len(files) - self._max_files]:
                    old.unlink(missing_ok=True)
