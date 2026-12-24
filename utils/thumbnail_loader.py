"""
Loads thumbnails in background threads so the UI stays responsive.

Worker threads only decode images to QImage. The conversion to QPixmap and all
access to the cache happen in the main thread, as Qt requires.
"""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtGui import QImage, QPixmap

from utils.image_utils import load_qimage, thumbnail_cache

_WORKERS_PER_SIZE = 2


class ThumbnailLoader(QObject):
    # path, thumbnail size; emitted in the main thread, also after a failure
    ready = Signal(str, int)

    _decoded = Signal(str, int, object, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        # One pool per size: many small collection thumbnails must not delay
        # the previews of the images in the collage.
        self._pools: dict[int, ThreadPoolExecutor] = {}
        self._pending: set[tuple[str, int]] = set()
        # Failed files with their modification time; retried once it changes
        self._failed: dict[tuple[str, int], Optional[int]] = {}
        self._closed = False
        self._decoded.connect(
            self._on_decoded, Qt.ConnectionType.QueuedConnection)

    def request(self, path: str, size: int) -> Optional[QPixmap]:
        """Return the cached thumbnail, or None and load it in the background.

        ``ready`` is emitted once loading has finished.
        """
        pixmap = thumbnail_cache.get(path, size)
        if pixmap is not None:
            return pixmap
        key = (path, size)
        if self._closed or key in self._pending or self.has_failed(path, size):
            return None
        self._failed.pop(key, None)
        self._pending.add(key)
        if size not in self._pools:
            self._pools[size] = ThreadPoolExecutor(
                _WORKERS_PER_SIZE, thread_name_prefix=f"thumbnail-{size}")
        self._pools[size].submit(self._decode, path, size)
        return None

    def has_failed(self, path: str, size: int) -> bool:
        """True if the file could not be read and has not changed since."""
        key = (path, size)
        return key in self._failed and self._failed[key] == _mtime(path)

    def shutdown(self) -> None:
        """Drop queued work and wait for the images being decoded."""
        self._closed = True
        for pool in self._pools.values():
            pool.shutdown(wait=True, cancel_futures=True)
        self._pools.clear()
        self._pending.clear()

    def _decode(self, path: str, size: int) -> None:    # worker thread
        mtime = _mtime(path)
        self._decoded.emit(path, size, load_qimage(path, size), mtime)

    @Slot(str, int, object, object)
    def _on_decoded(self, path: str, size: int,
                    image: Optional[QImage], mtime: Optional[int]) -> None:
        self._pending.discard((path, size))
        if image is None:
            self._failed[(path, size)] = mtime
        else:
            thumbnail_cache.put(path, size, QPixmap.fromImage(image))
        self.ready.emit(path, size)


def _mtime(path: str) -> Optional[int]:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


# Global loader instance
thumbnail_loader = ThumbnailLoader()
