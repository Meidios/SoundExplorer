"""Read peak detail only for the latest zoomed viewport."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event

import numpy as np
import soundfile as sf
from PySide6.QtCore import QObject, Signal

from soundexplorer_core.safety import recovery_advice


def window_peaks(path, data, start, end, pixels, cancel):
    """Reduce aligned frame bins in bounded blocks. No full-file allocation."""
    count = min(pixels, end - start)
    edges = np.linspace(start, end, count + 1, dtype=np.int64)
    with sf.SoundFile(path) if data is None else nullcontext() as source:
        if cancel.is_set():
            return None
        if source is not None:
            source.seek(start)
            channels = source.channels
        else:
            channels = 1 if data.ndim == 1 else data.shape[1]
        peaks = np.zeros((count, channels), np.float32)
        cursor = start
        while cursor < end:
            if cancel.is_set():
                return None
            stop = min(end, cursor + max(1024, 524288 // channels))
            block = (
                source.read(stop - cursor, dtype="float32", always_2d=True) if source is not None else data[cursor:stop]
            )
            if len(block) != stop - cursor:
                raise ValueError("Audio ended before the visible range")
            values = np.abs(np.asarray(block, dtype=np.float32).reshape(-1, channels))
            first = edges.searchsorted(cursor, side="right") - 1
            last = edges.searchsorted(stop)
            indices = edges[first:last] - cursor
            indices[0] = 0
            np.maximum(peaks[first:last], np.maximum.reduceat(values, indices, axis=0), out=peaks[first:last])
            cursor = stop
        return peaks.T


class DetailReader(QObject):
    ready = Signal(int, object)
    failed = Signal(int, str)

    def __init__(self, parent):
        super().__init__(parent)
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="waveform-zoom")
        self.generation = 0
        self.cancel = Event()
        self.closed = False

    def invalidate(self):
        self.cancel.set()
        self.generation += 1

    def request(self, path, data, start, end, pixels):
        if self.closed:
            return
        self.invalidate()
        self.cancel = Event()
        self.pool.submit(self._read, self.generation, self.cancel, path, data, start, end, pixels)

    def _read(self, generation, cancel, *args):
        if cancel.is_set():
            return
        try:
            result = window_peaks(*args, cancel)
            if not cancel.is_set():
                self.ready.emit(generation, result)
        except Exception as error:
            if not cancel.is_set():
                self.failed.emit(generation, recovery_advice(error))

    def close(self, shutdown=None):
        self.closed = True
        self.invalidate()
        if shutdown is None:
            self.pool.shutdown(wait=True, cancel_futures=True)
        else:
            shutdown.stop_pool(self.pool)
