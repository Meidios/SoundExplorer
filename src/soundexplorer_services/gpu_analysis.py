"""Workspace-owned GPU queue. No device discovery or OpenCL work runs on the UI thread."""

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from soundexplorer_core.analysis import _true_peak, verify_peak_tiles
from soundexplorer_services.opencl_features import FeatureKernels, prepare_feature_inputs
from soundexplorer_services.opencl_peaks import _TILE, OpenCLPeaks

_log = logging.getLogger("soundexplorer.analysis")


def gpu_candidate(frames, channels, rate):
    """Shared admission thresholds for header hints and decoded audio."""
    return 1 <= channels <= 8 and frames >= 16384 and (
        channels > 2 or frames >= 32768 or (rate is not None and FeatureKernels.supports_shape(frames, channels, rate))
    )


class GpuAnalysis:
    def __init__(self, enabled=True):
        self._enabled = enabled
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sound-gpu")
        self._pending = 0
        self._startup = None
        self._closed = False
        self._device = None
        self.device_name = None

    def set_enabled(self, enabled):
        with self._lock:
            if self._closed or self._enabled == enabled:
                return
            self._enabled = enabled
            if not enabled and self._startup is not None:
                self._startup = None
                self._pool.submit(self._release)

    def close(self, shutdown=None):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._enabled = False
            if self._startup is not None:
                self._pool.submit(self._release)
        if shutdown is None:
            self._pool.shutdown()
        else:
            shutdown.stop_pool(self._pool, cancel_futures=False)

    def _release(self):
        self.device_name = None
        device, self._device = self._device, None
        if device is not None:
            device.close()

    def _disable_device(self, error):
        _log.warning("GPU analysis unavailable (%s), using CPU", type(error).__name__)
        self._release()

    def _initialize(self):
        try:
            # All OpenCL calls stay on this thread. The short-lived helper
            # computes only the FFT table and CPU reference during setup.
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="sound-gpu-host") as host:
                inputs = host.submit(prepare_feature_inputs)
                self._device = OpenCLPeaks()
            # Check interpolation, channel handling and an incomplete tile
            # before trusting any result from this driver.
            probe = np.zeros((2 * _TILE + 5, 2), dtype=np.float32)
            probe[_TILE - 1, 0], probe[_TILE, 1], probe[-1, 0] = 0.85, -0.85, 0.9
            tiles = self._device.screen(probe, lambda: False)
            if verify_peak_tiles(probe, tiles, _TILE) != _true_peak(probe):
                raise ValueError("GPU peak self-test failed")
            self._device.prepare_features(inputs)
            self.device_name = self._device.name
            _log.info("GPU analysis ready: %s memory=%s transforms=%s", self.device_name,
                      self._device.memory_type, self._device._features is not None)
        except Exception as error:
            self._disable_device(error)

    def needs_warmup(self):
        with self._lock:
            return os.name == "nt" and self._enabled and not self._closed and self._startup is None

    def _start_locked(self):
        if self._startup is None:
            self._startup = self._pool.submit(self._initialize)
        return self._startup

    def warm_up(self):
        """Schedule discovery once. Scans and decoders never wait for it."""
        with self._lock:
            if self._enabled and not self._closed and os.name == "nt":
                return self._start_locked()
        return None

    def _screen(self, data, rate, cancelled):
        try:
            if self._device is not None:
                def stopped():
                    return cancelled() or not self._enabled

                if rate is None:
                    tiles = self._device.screen(data, stopped)
                    return (tiles, None) if tiles is not None else None
                return self._device.analyze(data, rate, stopped)
        except Exception as error:
            self._disable_device(error)
        finally:
            with self._lock:
                self._pending -= 1
        return None

    def submit(self, data, cancelled, *, allow_start=True, sample_rate=None):
        # Small clips finish faster on the CPU. Do not copy strided arrays
        # or accept arbitrary layouts at the native driver boundary.
        if (
            os.name != "nt" or data.ndim != 2
            or data.dtype != np.float32 or not data.flags.c_contiguous
            or not gpu_candidate(len(data), data.shape[1], sample_rate)
        ):
            return None
        with self._lock:
            if not self._enabled or self._closed or cancelled():
                return None
            if self._startup is None:
                if allow_start:
                    self._start_locked()
                return None
            device = self._device
            if not self._startup.done() or device is None:
                return None
            # Keep the original cap for long prefixes. Each additional
            # transform submission references at most 16 MiB of decoded data.
            full = sample_rate is not None and device.can_transform(data, sample_rate)
            if not full and data.shape[1] <= 2 and len(data) < 32768:
                return None
            if self._pending >= (6 if full else 3):
                return None
            task = self._pool.submit(self._screen, data, sample_rate if full else None, cancelled)
            self._pending += 1
            return task

    def transforms(self, task, data, rate):
        # Only analysis workers wait. A busy device must not stall the
        # queue indefinitely or delay CPU work on peak-only jobs.
        device = self._device
        if not task.done() and (device is None or not device.can_transform(data, rate)):
            return None
        try:
            result = task.result(timeout=0.015)
        except TimeoutError:
            return None
        return result[1] if result is not None else None

    @staticmethod
    def result(task, data):
        # Never wait again for the same job.
        if not task.done():
            return None
        result = task.result()
        tiles = result[0] if result is not None else None
        return verify_peak_tiles(data, tiles, _TILE) if tiles is not None else None
