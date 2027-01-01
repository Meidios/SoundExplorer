"""Waveform, color and region jobs for previews and local prefetch."""
import concurrent.futures
import logging
import os
import time

import numpy as np
from PySide6.QtCore import QThread, Signal

from soundexplorer_core.analysis import MAIN_FAST_WAVEFORM_BINS, stream_waveform_and_prefix, stream_waveform_envelope
from soundexplorer_core.events import DEFAULT_REGIONS, RegionDetector, RegionSettings
from soundexplorer_core.safety import error_code
from soundexplorer_core.source_identity import SourceIdentity
from soundexplorer_core.spectral_windows import FFT_SIZE, SpectralWindows
from soundexplorer_services.analysis_io import AnalysisReads


def detect_audio_regions(data, sr, threshold_db=None, min_gap_ms=None, min_dur_ms=None):
    settings = DEFAULT_REGIONS
    if any(value is not None for value in (threshold_db, min_gap_ms, min_dur_ms)):
        settings = RegionSettings(
            -80.0 if threshold_db is None else threshold_db,
            100 if min_gap_ms is None else min_gap_ms,
            50 if min_dur_ms is None else min_dur_ms,
        )
    detector = RegionDetector(settings)
    detector.feed(data, sr)
    return detector.regions()


def _spectral_fc(t):
    S = [
        (0.00, 60, 90, 255),
        (0.14, 90, 140, 255),
        (0.28, 210, 80, 255),
        (0.42, 255, 60, 120),
        (0.56, 255, 160, 40),
        (0.70, 255, 230, 50),
        (0.84, 210, 255, 80),
        (1.00, 110, 255, 170),
    ]
    if t <= 0:
        return S[0][1:]
    if t >= 1:
        return S[-1][1:]
    for j in range(len(S) - 1):
        if t <= S[j + 1][0]:
            t0, r0, g0, b0 = S[j]
            t1, r1, g1, b1 = S[j + 1]
            f = (t - t0) / (t1 - t0) if t1 != t0 else 0
            return (int(r0 + (r1 - r0) * f), int(g0 + (g1 - g0) * f), int(b0 + (b1 - b0) * f))
    return S[-1][1:]


def _compute_spectral_colors(mono, sr, n_bins, *, cancelled=None):
    """Thread-safe spectral color computation."""
    if n_bins == 0:
        return []
    fft_n = FFT_SIZE
    half = fft_n // 2
    win = np.hanning(fft_n).astype(np.float32)
    spb = len(mono) / n_bins
    freqs = np.fft.rfftfreq(fft_n, 1.0 / sr)
    mn, mx = 80.0, min(sr / 2.0, 16000.0)
    lmn = np.log2(max(mn, 1))
    lsp = np.log2(max(mx, mn + 1)) - lmn
    centers = (np.arange(n_bins) * spb + spb / 2).astype(np.intp)
    centroids = np.zeros(n_bins, dtype=np.float64)
    silent = np.empty(n_bins, dtype=bool)
    # Keep one workspace per preview. NumPy's float32 FFT path converts
    # each row internally. Supply a contiguous double batch and narrow the
    # complex output before computing magnitudes, just as the original did.
    capacity = min(64, n_bins)
    fft_input = np.empty((capacity, fft_n), dtype=np.float64)
    transformed = np.empty((capacity, len(freqs)), dtype=np.complex128)
    spectrum = np.empty(transformed.shape, dtype=np.complex64)
    magnitudes = np.empty(transformed.shape, dtype=np.float32)
    weighted = np.empty(transformed.shape, dtype=np.float64)
    for start in range(0, n_bins, capacity):
        if cancelled and cancelled():
            raise concurrent.futures.CancelledError
        batch = slice(start, start + capacity)
        indices = centers[batch]
        count = len(indices)
        left, right = int(indices[0]) - half, int(indices[-1]) + half
        # Pad only the boundary batches, never make a padded copy of a long file.
        samples = mono[max(0, left) : right]
        if left < 0 or right > len(mono):
            samples = np.pad(samples, (max(0, -left), max(0, right - len(mono))))
        frames = np.lib.stride_tricks.sliding_window_view(samples, fft_n)[indices - indices[0]]
        np.multiply(frames, win, dtype=np.float32, out=fft_input[:count])
        spectrum[:count] = np.fft.rfft(fft_input[:count], axis=1, out=transformed[:count])
        spectra = np.abs(spectrum[:count], out=magnitudes[:count])
        totals = spectra.sum(axis=1)
        silent[batch] = totals < 1e-10
        np.multiply(freqs, spectra, out=weighted[:count])
        np.divide(weighted[:count].sum(axis=1), totals, out=centroids[batch], where=~silent[batch])
    colors = (np.log2(np.clip(centroids, mn, mx)) - lmn) / lsp
    return [(60, 60, 60) if quiet else _spectral_fc(value) for value, quiet in zip(colors, silent)]


class WaveformWorker(QThread):
    """Background thread: spectral colors + region detection."""

    waveformReady = Signal(str, object, object)
    colorsReady = Signal(str, list, object)
    regionsReady = Signal(str, object, object)

    def __init__(self, filepath, n_bins, settings, need_waveform=False, pause_event=None, *, source=None):
        super().__init__()
        self._fp = filepath
        self._source = source
        self._n_bins = n_bins
        self._cancel = False
        self._settings = settings
        self._need_waveform = need_waveform
        self._pause_event = pause_event
        self._reads = AnalysisReads()

    def cancel(self, *, shutdown=False):
        self._cancel = True
        if shutdown:
            self._reads.stop()

    def _check_cancel(self):
        if self._cancel:
            raise concurrent.futures.CancelledError

    def _wait_for_io(self):
        while self._pause_event is not None and self._pause_event.is_set() and not self._cancel:
            time.sleep(0.05)
        return not self._cancel

    def run(self):
        try:
            if not self._wait_for_io():
                return
            source = self._source or SourceIdentity.from_stat(self._reads.call(os.stat, self._fp))
            detect = self._settings.get("enable_region_detection", True)
            detector = RegionDetector(RegionSettings.from_config(self._settings)) if detect else None
            windows = SpectralWindows(self._n_bins) if self._settings.get("enable_spectral_colors", True) else None
            envelope, data, sample_rate, total_frames, _bytes_read, _read_seconds = self._reads.call(
                stream_waveform_and_prefix,
                self._fp,
                self._n_bins if self._need_waveform else 0,
                on_block=detector.feed if detector else None,
                on_long_block=windows.feed if windows else None,
                prefix_seconds=300.0,
                cancelled=lambda: self._cancel,
                wait_for_io=self._wait_for_io,
            )
            if self._cancel or not len(data):
                return
            if self._need_waveform:
                self.waveformReady.emit(self._fp, envelope, source)
            if windows:
                colors = _compute_spectral_colors(windows.mono(data), sample_rate, self._n_bins, cancelled=lambda: self._cancel)
                if self._cancel:
                    return
                self.colorsReady.emit(self._fp, colors, source)
            if detector and not self._cancel:
                regions = detector.regions(self._check_cancel)
                if not self._cancel:
                    self.regionsReady.emit(self._fp, regions, source)
        except concurrent.futures.CancelledError:
            return
        except Exception as error:
            if not self._cancel:
                logging.getLogger("soundexplorer.waveform").warning("Waveform analysis failed (%s)", error_code(error))


class FastWaveformWorker(QThread):
    waveformReady = Signal(str, object, object)

    def __init__(
        self, paths, bins=MAIN_FAST_WAVEFORM_BINS, parent=None, pause_event=None, *,
        source=None, prefetch_source=None,
    ):
        super().__init__(parent)
        self._paths = list(paths)
        self._source = source
        self._prefetch_source = prefetch_source
        self._bins = bins
        self._cancel = False
        self._pause_event = pause_event
        self._reads = AnalysisReads()

    def cancel(self, *, shutdown=False):
        self._cancel = True
        if shutdown:
            self._reads.stop()

    def _wait_for_io(self):
        while self._pause_event is not None and self._pause_event.is_set() and not self._cancel:
            time.sleep(0.05)
        return not self._cancel

    def run(self):
        for filepath in self._paths:
            if self._cancel:
                return
            try:
                if not self._wait_for_io():
                    return
                if self._prefetch_source is not None:
                    source = self._reads.call(self._prefetch_source, filepath)
                    if source is None:
                        continue
                else:
                    source = self._source or SourceIdentity.from_stat(self._reads.call(os.stat, filepath))
                envelope = self._reads.call(
                    stream_waveform_envelope, filepath, self._bins, lambda: self._cancel, self._wait_for_io
                )
                if self._cancel:
                    return
                if envelope:
                    self.waveformReady.emit(os.path.normpath(filepath), envelope, source)
            except Exception as error:
                if not self._cancel:
                    logging.getLogger("soundexplorer.waveform").warning("Fast waveform failed (%s)", error_code(error))
