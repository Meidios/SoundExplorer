"""Interrupt synchronous source reads without cancelling unrelated work on a reused thread."""

import os
import threading
import time
from concurrent.futures import CancelledError

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel.OpenThread.restype = wintypes.HANDLE
    _kernel.CancelSynchronousIo.argtypes = (wintypes.HANDLE,)
    _kernel.CancelSynchronousIo.restype = wintypes.BOOL
    _kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel.CloseHandle.restype = wintypes.BOOL
    # Required by CancelSynchronousIo. No thread is terminated.
    _THREAD_TERMINATE = 0x0001


def _interrupt(thread_id):
    handle = _kernel.OpenThread(_THREAD_TERMINATE, False, thread_id)
    if handle:
        try:
            # A read may just have returned or not yet entered the driver.
            _kernel.CancelSynchronousIo(handle)
        finally:
            _kernel.CloseHandle(handle)


class ReadActivity:
    """Apportion overlapping source time once across active decoders.

    A second with two readers advances each reader's clock by half a second.
    Only the boundaries take a lock. No lock spans a read or playback wait.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._active = 0
        self._last = self._clock = 0.0
        self.peak = 0

    def _advance(self, change):
        now = time.perf_counter()
        if self._active:
            self._clock += (now - self._last) / self._active
        self._last = now
        self._active += change
        self.peak = max(self.peak, self._active)
        return self._clock

    def enter(self):
        with self._lock:
            return self._advance(1)

    def leave(self, start):
        with self._lock:
            return self._advance(-1) - start


class AnalysisReads:
    """One job's read-only media calls. Never register SQLite, GPU or process-pool work."""

    def __init__(self):
        self._changed = threading.Condition()
        self._active = set()
        self._stopping = False

    def call(self, read, *args, **kwargs):
        thread_id = threading.get_native_id()
        with self._changed:
            if self._stopping:
                raise CancelledError
            self._active.add(thread_id)
        try:
            return read(*args, **kwargs)
        finally:
            with self._changed:
                self._active.remove(thread_id)
                if self._stopping:
                    self._changed.notify_all()

    def stop(self):
        if self._stopping:
            return
        with self._changed:
            self._stopping = True
            if self._active and os.name == "nt":
                threading.Thread(target=self._interrupt_pending, name="cancel-analysis-io").start()

    def _interrupt_pending(self):
        # Hold the registration lock across the syscall. A reader cannot leave
        # its scope and start an unrelated operation with the same native ID.
        delay = 0.05
        with self._changed:
            while self._active:
                for thread_id in self._active:
                    _interrupt(thread_id)
                self._changed.wait(delay)
                delay = min(1.0, delay * 2)
