"""Create's waiting display. Only the worker supplies counts and audio data."""

import numpy as np
from PySide6.QtCore import QElapsedTimer, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from . import motion, theme
from .batch import BatchDialog, BatchWorker
from .controls import ElidedLabel
from .i18n import tr

STEP = 6
ROWS = 23
HALF = ROWS // 2
REVEAL_MS = 300
HOLD_MS = 120
MORPH_MS = 180
CYCLE_MS = HOLD_MS + MORPH_MS


class WaveMatrix(QWidget):
    """Reveal the first cut, then cycle through real envelopes at a steady pace."""

    def __init__(self, reduced):
        super().__init__()
        self.reduced = reduced
        self.setFixedHeight((ROWS + 4) * STEP)
        self.clock = QElapsedTimer()
        self.clock.start()
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self.update)
        self.candidates = []
        self.waves = []
        self.received = 0
        self.index = self.previous = 0
        self.switch_at = 0
        self.setAccessibleName(tr("Waveform"))

    def showEvent(self, event):
        super().showEvent(event)
        if not self.reduced:
            self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def set_waveform(self, peaks):
        if self.candidates and self.reduced:
            return
        if not self.candidates:
            self.received = self.clock.elapsed()
            self.update()
        elif len(self.candidates) == 1:
            # A late second cut must start from the waveform still on screen.
            self.switch_at = max(self.received + REVEAL_MS + HOLD_MS, self.clock.elapsed())
        self.candidates.append(peaks)
        if hasattr(self, "grid_x"):
            self.waves.append(self._fit_waveform(peaks))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        n = max(1, self.width() // STEP - 4)
        left = (self.width() - n * STEP) // 2 + 1
        self.cells = [QRect(left + x * STEP, (y + 2) * STEP + 1, STEP - 2, STEP - 2)
                      for x in range(n) for y in range(ROWS)]
        self.grid_x = np.linspace(0, 1, n)[:, None]
        self.grid_y = np.arange(HALF, -HALF - 1, -1)[None, :]
        rng = np.random.default_rng(19)
        self.noise = rng.random((n, ROWS))
        self.digits = [(i, int(rng.integers(4, ROWS - 4))) for i in range(1, n - 1, 5)]
        self.waves = [self._fit_waveform(peaks) for peaks in self.candidates]

    def _fit_waveform(self, peaks):
        # Preserve short transients when combining several peak bins per column.
        bins = np.arange(len(self.grid_x)) * len(peaks) // len(self.grid_x)
        low = np.minimum.reduceat(peaks[:, 0], bins)
        high = np.maximum.reduceat(peaks[:, 1], bins)
        return np.array([low, high])[:, :, None] * HALF

    def _wave_field(self, elapsed):
        if len(self.waves) > 1 and elapsed >= self.switch_at:
            # Only change the pair on a cycle boundary. A burst of worker
            # results must not change the destination halfway through a morph.
            skipped = (elapsed - self.switch_at) // CYCLE_MS
            self.previous = (self.index + skipped) % len(self.waves)
            self.index = (self.previous + 1) % len(self.waves)
            self.switch_at += (skipped + 1) * CYCLE_MS
        bounds = self.waves[self.index]
        age = elapsed - (self.switch_at - CYCLE_MS)
        if self.previous != self.index and age < MORPH_MS:
            start = self.waves[self.previous]
            t = age / MORPH_MS
            bounds = start + (bounds - start) * (t * t * (3 - 2 * t))
        low, high = bounds
        # Fractional coverage softens the moving tips without blurring the grid.
        coverage = np.clip(1 + np.minimum(self.grid_y - low, high - self.grid_y), 0, 1)
        return coverage * (.94 - .24 * abs(self.grid_y) / HALF)

    def _levels(self, elapsed):
        x, y = self.grid_x, self.grid_y
        t = elapsed / 1000
        age = elapsed - self.received
        resolved = bool(self.waves) and (self.reduced or age >= REVEAL_MS)
        if resolved:
            field = self._wave_field(elapsed)
            scan = ((age - REVEAL_MS) * .00065 % 1.3) - .15
        else:
            # Slow, coherent changes keep the blocks legible between timer ticks.
            grain = self.noise + .19 * np.sin(13 * self.noise + 5 * t + x * 19)
            height = 6 + 2.6 * np.sin(x * 17 - 3 * t) + 1.6 * np.sin(x * 41 + t * 4)
            field = np.clip((height - abs(y) + 3) / 6, 0, 1) * (.21 + .64 * grain)
            scan = (t * .65 % 1.3) - .15
            if self.waves:
                scan = age / REVEAL_MS * 1.4 - .2
                reveal = np.clip((scan - x + .15) / .3, 0, 1)
                field += (self._wave_field(elapsed) - field) * reveal * reveal * (3 - 2 * reveal)
        glow = np.maximum(0, 1 - abs(x - scan) * 10) if not self.reduced else 0
        levels = np.rint(np.clip(field * (1 + .6 * glow), 0, 1) * 10).astype(int)
        if not self.reduced:
            levels[(levels > 2) & (glow > .65)] = 11
        return levels, resolved, scan

    def paintEvent(self, event):
        elapsed = 0 if self.reduced else self.clock.elapsed()
        levels, resolved, scan = self._levels(elapsed)
        digits = []
        if not self.reduced and not resolved:
            for i, j in self.digits:
                if self.waves and self.grid_x[i, 0] < scan + .06:
                    continue
                value = int(self.noise[i, j] * 100 + elapsed // 155) % 10
                digits.append((self.cells[i * ROWS + j].center(), str(value)))
                levels[i - 1:i + 2, j - 1:j + 2] = 0

        batches = [[] for _ in range(12)]
        for rect, level in zip(self.cells, levels.flat, strict=True):
            if level:
                batches[level].append(rect)
        with QPainter(self) as painter:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(theme.CANVAS))
            painter.drawRoundedRect(self.rect(), theme.RADIUS, theme.RADIUS)
            for level, rects in enumerate(batches):
                if rects:
                    ink = QColor(*theme.ACCENT_RGB) if level == 11 else QColor(theme.WAVE_TEXT)
                    ink.setAlpha(min(255, 26 * level))
                    painter.setBrush(ink)
                    painter.drawRects(rects)
            if digits:
                font = theme.numeric_font(self)
                font.setPixelSize(12)
                painter.setFont(font)
                painter.setPen(QColor(theme.WAVE_TEXT))
                for point, digit in digits:
                    painter.drawText(QRect(point.x() - 7, point.y() - 9, 16, 18), Qt.AlignCenter, digit)


class GenerationWorker(BatchWorker):
    stage = Signal(str)
    waveform = Signal(object)


class GenerationDialog(BatchDialog):
    worker_type = GenerationWorker

    def setup_ui(self, title):
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(theme.INSET)
        header = QHBoxLayout()
        self.stage = QLabel(tr("Searching…"))
        self.stage.setObjectName("supportHeading")
        self.count = theme.audio_readout(QLabel())
        header.addWidget(self.stage, 1)
        header.addWidget(self.count)
        layout.addLayout(header)
        self.matrix = WaveMatrix(motion.reduced(self.parentWidget()))
        if self.matrix.reduced:
            self.task.preview_limit = 1
        layout.addWidget(self.matrix)
        footer = QHBoxLayout()
        self.message = ElidedLabel()
        self.message.setObjectName("secondary")
        footer.addWidget(self.message, 1)
        self.cancel.setMinimumWidth(90)
        footer.addWidget(self.cancel)
        layout.addLayout(footer)
        self.task.stage.connect(self.change_stage)
        self.task.waveform.connect(self.matrix.set_waveform)
        self.resize(min(532, self.screen().availableGeometry().width() - 48), self.sizeHint().height())

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setBrush(QColor(theme.colors.background))
            painter.setPen(QColor(theme.colors.line))
            rect = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
            painter.drawRoundedRect(rect, theme.RADIUS, theme.RADIUS)

    def change_stage(self, title):
        self.stage.setText(tr(title))
        self.message.setText("")
        self.count.clear()

    def update_progress(self, current, total, title):
        self.message.setText(title)
        self.count.setText(f"{current + 1:02} / {total:02}" if total else "")
