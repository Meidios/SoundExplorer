import os

import numpy as np
import soundfile as sf
from PySide6.QtCore import (
    Qt,
    QThread,
    Signal,
)
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QVBoxLayout,
)

from soundexplorer_core.safety import recovery_advice

from . import theme
from .i18n import tr


def spectrogram(reader, start, end, cancelled):
    """Peak spectrum across channels, logarithmic frequency and linear source time."""
    width, height, size = 1024, 384, 2048
    rate = reader.samplerate
    step = max(size // 4, (end - start) // (width * 8))
    edges = np.geomspace(max(20, rate / size), rate / 2, height)
    indices = np.round(edges * size / rate).astype(int)
    window = np.hanning(size)
    levels = np.zeros((width, height), dtype=np.float32)
    reader.seek(start)
    offset = start
    while offset < end and not cancelled():
        length = min(end - offset, max(65536, step * 32))
        length = min(length, 262144)
        block = reader.read(min(end - offset, length + size), dtype="float32", always_2d=True)
        if not len(block):
            break
        if len(block) < length + size:
            block = np.pad(block, ((0, length + size - len(block)), (0, 0)))
        for i in range(0, length, step):
            spectrum = np.abs(np.fft.rfft(block[i:i + size] * window[:, None], axis=0)).max(axis=1)
            peak = np.maximum.reduceat(spectrum, indices) * (2 / window.sum())
            x = (offset + i - start) * width // (end - start)
            stop = min(width, (offset + i + step - start) * width // (end - start))
            segment = levels[x:max(x + 1, stop)]
            np.maximum(segment, peak, out=segment)
        offset += length
        reader.seek(offset)
    normalized = np.clip(1 + 20 * np.log10(np.maximum(levels.T[::-1], 1e-8)) / 96, 0, 1)
    palette = np.array([[10, 14, 24], [25, 41, 79], [34, 123, 157], [102, 209, 180], [253, 214, 124], [255, 249, 223]])
    rgba = np.empty((height, width, 4), dtype=np.uint8)
    for c in range(3):
        rgba[:, :, c] = np.interp(normalized, np.linspace(0, 1, len(palette)), palette[:, c])
    rgba[:, :, 3] = 255
    image = QImage(rgba.data, width, height, width * 4, QImage.Format_RGBA8888).copy()
    return image, (start / rate, end / rate, edges[0], edges[-1])


class AnalyzerWorker(QThread):
    completed = Signal(object, str)
    spectrum = Signal(object, object)
    failed = Signal(str)

    def __init__(self, file_path, parent=None, bounds=None):
        super().__init__(parent)
        self.file_path = file_path
        self.bounds = bounds

    def run(self):
        try:
            with sf.SoundFile(self.file_path) as reader:
                start, end = self.bounds or (0, reader.frames)
                if not 0 <= start < end <= reader.frames:
                    raise ValueError(tr("Invalid analysis interval"))
                sr = reader.samplerate
                reader.seek(start)
                data = reader.read(min(end - start, sr * 30, 2_880_000), dtype="float32", always_2d=True)
            if self.isInterruptionRequested():
                return
            mono = data.mean(axis=1) if data.shape[1] > 1 else data[:, 0]
            bpm = AnalyzerDialog._detect_bpm(mono, sr)
            if self.isInterruptionRequested():
                return
            key = AnalyzerDialog._detect_key(mono, sr)
            if not self.isInterruptionRequested():
                self.completed.emit(bpm, key)
                with sf.SoundFile(self.file_path) as reader:
                    self.spectrum.emit(*spectrogram(reader, start, end, self.isInterruptionRequested))
        except Exception as error:
            self.failed.emit(tr(recovery_advice(error)))


class AnalyzerDialog(QDialog):
    def __init__(self, file_path, parent=None, bounds=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Analyzer · Spectrogram, BPM and key"))
        self.setMinimumSize(540, 350)
        self.resize(860, 510)
        self.file_path = file_path
        vb = QVBoxLayout(self)
        vb.setSpacing(12)
        vb.setContentsMargins(16, 16, 16, 16)

        # File info
        vb.addWidget(QLabel(tr("<b>File:</b> {0}", os.path.basename(file_path))))

        # Results
        self.lblBPM = QLabel(tr("BPM: Analyzing..."))
        self.lblKey = QLabel(tr("Key: Analyzing..."))
        vb.addWidget(self.lblBPM)
        vb.addWidget(self.lblKey)
        self.spectrum = QLabel(tr("Analyzing selection…") if bounds else tr("Analyzing recording…"))
        self.spectrum.setMinimumSize(320, 180)
        self.spectrum.setScaledContents(True)
        self.spectrum.setMouseTracking(True)
        self.spectrum.mouseMoveEvent = self.inspect_frequency
        self.legend = theme.audio_readout(QLabel(tr("Time  ·  Log frequency  ·  −96 to 0 dBFS")))
        vb.addWidget(self.spectrum, 1)
        vb.addWidget(self.legend)

        # Close button
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)
        vb.addWidget(bb)

        self._worker = AnalyzerWorker(file_path, self, bounds)
        self._worker.spectrum.connect(self.show_spectrum)
        self._worker.completed.connect(self._analysis_ready)
        self._worker.failed.connect(self._analysis_failed)
        self._worker.start()

    def show_spectrum(self, image, axes):
        self.axes = axes
        self.spectrum.setPixmap(QPixmap.fromImage(image))
        self.spectrum.setMinimumSize(320, 180)
        start, end, low, high = axes
        self.legend.setText(tr("{0:.3f} – {1:.3f} s   ·   {2:.0f} – {3:.0f} Hz (log)   ·   −96 to 0 dBFS", start, end, low, high))

    def inspect_frequency(self, event):
        if hasattr(self, "axes"):
            start, end, low, high = self.axes
            t = start + event.position().x() / self.spectrum.width() * (end - start)
            hz = low * (high / low) ** (1 - event.position().y() / self.spectrum.height())
            self.legend.setText(tr("{0:.3f} s   ·   {1:,.0f} Hz   ·   −96 to 0 dBFS", t, hz))

    def _analysis_ready(self, bpm, key):
        self.lblBPM.setText(f"<b>BPM:</b> {bpm:.1f}" if bpm is not None else tr("<b>BPM:</b> Unavailable"))
        self.lblKey.setText(tr("<b>Key:</b> {0}", key))

    def _analysis_failed(self, message):
        self.spectrum.setText(message)
        self.lblBPM.setText(tr("<b>BPM:</b> Error - {0}", message))
        self.lblKey.setText(tr("<b>Key:</b> Error"))

    def reject(self):
        if self._worker.isRunning():
            self._worker.requestInterruption()
            self._worker.finished.connect(self.reject, Qt.SingleShotConnection)
            self.legend.setText(tr("Stopping analysis…"))
            return
        super().reject()

    @staticmethod
    def _detect_bpm(mono, sr):
        # Keep the onset time grid comparable across project sample rates.
        hop = max(1, round(sr * 0.005))
        n_fft = 8 * hop
        if len(mono) < n_fft + hop:
            return None
        frames = np.lib.stride_tricks.sliding_window_view(mono, n_fft)[::hop]
        magnitude = np.abs(np.fft.rfft(frames * np.hanning(n_fft), axis=1))
        onset = np.concatenate(([0.0], np.maximum(np.diff(magnitude, axis=0), 0).sum(axis=1)))
        # A sustained pitch can produce tiny periodic FFT leakage.
        if np.max(onset) < max(1e-8, 0.04 * np.max(magnitude.sum(axis=1))):
            return None
        onset = onset / (np.max(onset) + 1e-8)
        acf = np.correlate(onset, onset, mode="full")[len(onset) - 1 :]
        if not len(acf) or acf[0] <= 1e-12:
            return None
        acf = acf / acf[0]
        lo, hi = round(sr / (3 * hop)), round(sr / hop)
        peaks = [lag for lag in range(lo, min(hi + 1, len(acf) - 1))
                 if acf[lag] >= 0.2 and acf[lag - 1] < acf[lag] >= acf[lag + 1]]
        if not peaks:
            return None
        best = max(peaks, key=lambda i: acf[i])
        # Equally accented hits can make every other beat the strongest peak.
        lag = next((i for i in peaks if abs(2 * i - best) <= 1 and acf[i] >= 0.75 * acf[best]), best)
        if len(acf) < 2 * lag:
            return None
        left, middle, right = acf[lag - 1:lag + 2]
        shift = 0.5 * (right - left) / (2 * middle - left - right)
        return float(np.clip(60 * sr / ((lag + shift) * hop), 60, 180))

    @staticmethod
    def _detect_key(mono, sr):
        n_fft = 8192
        hop = 4096
        chroma = np.zeros(12)
        if len(mono) < n_fft:
            return tr("Unavailable")
        frames = np.lib.stride_tricks.sliding_window_view(mono, n_fft)[::hop][:200]
        spectra = np.abs(np.fft.rfft(frames * np.hanning(n_fft), axis=1)).sum(axis=0)
        freqs = np.fft.rfftfreq(n_fft, 1 / sr)
        mask = (freqs >= 80) & (freqs <= 5000)
        midi = 69 + 12 * np.log2(freqs[mask] / 440.0)
        classes = np.rint(midi).astype(int) % 12
        band = spectra[mask]
        # Silence, broadband impulses and isolated pitches do not establish
        # a major/minor key. Count prominent *distinct* pitch classes first.
        if len(band) < 3 or band.max() < max(1e-7, 4 * band.mean()):
            return tr("Unavailable")
        peaks = ((band[1:-1] > band[:-2]) & (band[1:-1] >= band[2:])
                 & (band[1:-1] >= 0.1 * band.max()))
        if len(np.unique(classes[1:-1][peaks])) < 3:
            return tr("Unavailable")
        weights = band / (1 + 0.1 * np.abs(midi - 60))
        chroma = np.bincount(classes, weights=weights, minlength=12).astype(float)
        chroma = chroma / (np.sum(chroma) + 1e-8)
        # Krumhansl-Schmuckler key profiles
        major = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
        minor = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
        major = major / np.sum(major)
        minor = minor / np.sum(minor)
        notes = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
        best_corr = 0.45
        best_key = tr("Unavailable")
        for shift in range(12):
            chroma_shifted = np.roll(chroma, -shift)
            corr_maj = np.corrcoef(chroma_shifted, major)[0, 1]
            corr_min = np.corrcoef(chroma_shifted, minor)[0, 1]
            if not np.isnan(corr_maj) and corr_maj > best_corr:
                best_corr = corr_maj
                best_key = tr("{0} Major", notes[shift])
            if not np.isnan(corr_min) and corr_min > best_corr:
                best_corr = corr_min
                best_key = tr("{0} Minor", notes[shift])
        return best_key
