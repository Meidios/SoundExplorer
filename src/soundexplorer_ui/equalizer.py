"""Inspector EQ. Audition and transfers share an immutable processing snapshot."""

from dataclasses import replace
from math import log, log10

import numpy as np
from PySide6.QtCore import QEasingCurve, QPointF, QRectF, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from soundexplorer_core.processing import CUTS, FLAT, MODES, Band, Processing

from . import motion, theme
from .chrome import button
from .i18n import add_options, tr
from .studio_controls import DragDoubleSpinBox


class OutputChannel(QComboBox):
    def sizeHint(self):
        size = super().sizeHint()
        size.setWidth(max(78, self.fontMetrics().horizontalAdvance(self.currentText()) + 32))
        return size

    def minimumSizeHint(self):
        size = self.sizeHint()
        size.setWidth(78)
        return size


class Response(QWidget):
    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.setMinimumHeight(108)
        self.setCursor(Qt.CrossCursor)
        self.setMouseTracking(True)
        self.dragging = False
        self.hovered = self._hover_target = None
        self.hover = motion.Tween(self)
        self.influence = motion.Tween(self)
        self.changed_bands = set()
        self.emphasis = motion.Tween(self, done=self.changed_bands.clear)
        self.release = motion.Tween(self, done=self.clear)
        self.setToolTip(
            tr("Drag a point to edit · Wheel changes Q · Double-click empty space to add a band\n"
            "Double-click a point to reset gain or bypass a cut · Right-click an added point to remove it")
        )
        self.window_fn = np.hanning(4096)[:, None]
        self.clear()

    def clear(self):
        self.release.snap()
        self.samples = None
        self.peaks = np.array([])
        self.held = np.array([])
        self.hold_remaining = np.array([])
        self.spectrum = None
        self.update()

    def end_monitor(self, playing):
        if playing:
            if self.release.running:
                self.clear()
        elif not self.panel.player.playing and self.spectrum is not None and not self.release.running:
            self.release.to(1, 320, start=0., curve=QEasingCurve.Linear)

    def monitor(self, player):
        rate, chunks = player.take_monitor()
        if not chunks or not rate or not self.isVisible():
            return
        block = np.concatenate(chunks)
        if self.panel.mono_monitor:
            block = block[:, :1]
        if self.samples is None or self.samples.shape[1] != block.shape[1]:
            self.samples = np.zeros((len(self.window_fn), block.shape[1]), np.float32)
            self.peaks = np.full(block.shape[1], -90.0)
            self.held = self.peaks.copy()
            self.hold_remaining = np.zeros(block.shape[1])
            self.spectrum = None
        count = min(len(block), len(self.samples))
        self.samples[:-count] = self.samples[count:]
        self.samples[-count:] = block[-count:]
        level = 20 * np.log10(np.max(np.abs(block), axis=0).clip(min=1e-5))
        elapsed = len(block) / rate
        self.peaks = np.maximum(level, self.peaks - 28 * elapsed)
        rising = level >= self.held
        self.hold_remaining = np.where(rising, .55, np.maximum(0., self.hold_remaining - elapsed))
        self.held = np.maximum(self.peaks, self.held - np.where(self.hold_remaining > 0, 0., 36 * elapsed))
        bins = np.abs(np.fft.rfft(self.samples * self.window_fn, axis=0)).max(axis=1)
        db = 20 * np.log10((bins / (len(self.samples) / 4)).clip(min=1e-5))
        if self.spectrum is not None:
            db = np.maximum(db, self.spectrum[1] - 84 * elapsed)
        self.spectrum = np.fft.rfftfreq(len(self.samples), 1 / rate), db
        self.update()

    def plot(self):
        return QRectF(9, 9, max(1, self.width() - 56), self.height() - 29)

    def point(self, band):
        rect = self.plot()
        x = log(min(band.hz, self.panel.maximum) / 20) / log(self.panel.maximum / 20)
        gain = band.gain
        if band.mode in CUTS:
            gain = max(-18, min(18, 20 * log10(band.q))) if band.enabled else 0
        return QPointF(rect.left() + x * rect.width(), rect.center().y() - rect.height() * gain / 36)

    def nearest(self, event):
        return min(
            range(len(self.panel.bands)),
            key=lambda i: (event.position() - self.point(self.panel.bands[i])).manhattanLength(),
        )

    def hit(self, event):
        index = self.nearest(event)
        offset = event.position() - self.point(self.panel.bands[index])
        return index if QPointF.dotProduct(offset, offset) <= 100 else None

    def values(self, event):
        rect = self.plot()
        x = max(0, min(1, (event.position().x() - rect.left()) / rect.width()))
        gain = 36 * (rect.center().y() - event.position().y()) / rect.height()
        return round(20 * (self.panel.maximum / 20) ** x), round(max(-18, min(18, gain)), 1)

    def mousePressEvent(self, event):
        index = self.hit(event)
        self.dragging = index is not None and event.button() == Qt.LeftButton
        if self.dragging:
            self.panel.select(index)
            self._hover(index)
            self.influence.to(1)
        elif event.button() == Qt.RightButton and index is not None and index >= len(FLAT):
            self.panel.bands.pop(index)
            self.panel.select(index - 1)
            self.panel.apply()

    def mouseMoveEvent(self, event):
        if self.dragging and event.buttons() & Qt.LeftButton:
            hz, gain = self.values(event)
            band = self.panel.bands[self.panel.index]
            self.panel.update_band(replace(band, hz=hz, gain=0 if band.mode in CUTS else gain, enabled=True))
        else:
            self._hover(self.hit(event))

    def _hover(self, index):
        if index != self._hover_target:
            self._hover_target = index
            if index is None:
                self.hover.to(0)
            else:
                self.hover.to(1, start=0. if index != self.hovered else None)
                self.hovered = index

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.dragging = False
            self.influence.to(0)
            self._hover(self.hit(event))
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        if not self.dragging:
            self._hover(None)
        super().leaveEvent(event)

    def wheelEvent(self, event):
        self.panel.select(self.nearest(event))
        self.panel.q.stepBy(1 if event.angleDelta().y() > 0 else -1)
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        index = self.hit(event)
        if index is not None:
            self.panel.select(index)
            band = self.panel.bands[index]
            self.panel.update_band(replace(band, gain=0, enabled=band.mode not in CUTS))
        elif self.plot().contains(event.position()):
            self.panel.bands.append(Band(*self.values(event)))
            self.panel.select(len(self.panel.bands) - 1)
            self.panel.apply()

    def paintEvent(self, event):
        c = theme.colors
        accent = theme.SIGNAL_EQ if theme.signal else theme.GRAPHITE_EQ if theme.graphite else theme.highlight
        rect = self.plot()
        panel = self.panel
        x = np.linspace(rect.left(), rect.right(), int(rect.width()) + 1)
        hz = np.geomspace(20, panel.maximum, len(x))
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.fillRect(self.rect(), QColor("#202020" if theme.graphite else c.background))
            font = theme.numeric_font(self)
            font.setPixelSize(min(12, max(11, self.font().pixelSize() - 3)))
            p.setFont(font)
            for gain in (-12, 0, 12):
                y = self.point(Band(20, gain)).y()
                p.setPen(QColor(c.control if gain == 0 else c.line))
                p.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            for freq, text in ((50, "50"), (200, "200"), (1000, "1k"), (5000, "5k"), (16000, "16k")):
                if freq <= panel.maximum:
                    pos = self.point(Band(freq)).x()
                    p.setPen(QColor(c.line))
                    p.drawLine(QPointF(pos, rect.top()), QPointF(pos, rect.bottom()))
                    p.setPen(QColor(c.muted))
                    p.drawText(QRectF(pos - 14, rect.bottom(), 28, 19), Qt.AlignCenter, text)
            p.save()
            p.setClipRect(rect.adjusted(-1, -1, 1, 1))
            if self.spectrum is not None:
                db = np.interp(hz, *self.spectrum, right=-100) - 100 * self.release.level
                levels = rect.bottom() - np.clip(1 + db / 84, 0, 1) * rect.height()
                color = QColor(accent)
                color.setAlpha(65)
                p.setBrush(color)
                p.setPen(Qt.NoPen)
                p.drawPolygon(
                    QPolygonF([rect.bottomLeft(), *[QPointF(a, b) for a, b in zip(x, levels)], rect.bottomRight()])
                )
            z = np.exp(-2j * np.pi * hz / panel.rate)
            response = np.zeros(len(x))
            for i, band in enumerate(panel.bands):
                if not band.active:
                    continue
                b0, b1, b2, _, a1, a2 = band.coefficients(panel.rate)
                part = 20 * np.log10(np.abs((b0 + b1 * z + b2 * z * z) / (1 + a1 * z + a2 * z * z)))
                response += part
                if self.influence.level and i == panel.index:
                    center = rect.center().y()
                    shade = QColor(accent)
                    shade.setAlphaF(.19 * self.influence.level)
                    p.setPen(Qt.NoPen)
                    p.setBrush(shade)
                    y = center - np.clip(part, -18, 18) * rect.height() / 36
                    p.drawPolygon(QPolygonF([QPointF(rect.left(), center),
                                             *[QPointF(a, b) for a, b in zip(x, y)], QPointF(rect.right(), center)]))
            color = QColor(accent if panel.enabled.isChecked() else c.disabled)
            p.setPen(QPen(color, 1.7))
            p.drawPolyline(
                QPolygonF([QPointF(a, rect.center().y() - rect.height() * db / 36) for a, db in zip(x, response)])
            )
            p.restore()
            for i, band in enumerate(panel.bands):
                point_color = color if band.enabled else QColor(c.disabled)
                if i in self.changed_bands and self.emphasis.level:
                    p.setBrush(Qt.NoBrush)
                    p.setPen(QPen(motion.accent(.9 * self.emphasis.level), 2))
                    p.drawEllipse(self.point(band), 9., 9.)
                p.setPen(QPen(point_color, 2))
                p.setBrush(point_color if panel.index == i else QColor(c.surface))
                radius = 4.5 + (1.7 * self.hover.level if self.hovered == i else 0)
                p.drawEllipse(self.point(band), radius, radius)
            for db in (0, -24, -48):
                y = rect.top() - db * rect.height() / 60
                p.setPen(QColor(c.muted))
                p.drawText(QRectF(rect.right(), y - 7, 24, 14), Qt.AlignCenter, str(db))
            stereo = not panel.mono_monitor
            for i, label in enumerate(("L", "R") if stereo else ("M",)):
                meter = QRectF(rect.right() + 26 + i * 10, rect.top(), 7 if stereo else 15, rect.height())
                p.fillRect(meter, QColor(c.line))
                peak = self.peaks[i] - 80 * self.release.level if i < len(self.peaks) else -90
                if i < len(self.held) and (held := self.held[i] - 80 * self.release.level) > -60:
                    top = meter.bottom() - meter.height() * min(1., 1 + held / 60)
                    p.fillRect(QRectF(meter.x(), top, meter.width(), 2), QColor(c.warning if held >= 0 else accent))
                meter.setTop(meter.bottom() - meter.height() * max(0, min(1, 1 + peak / 60)))
                p.fillRect(meter, QColor(c.warning if peak >= 0 else accent))
                p.setPen(QColor(c.muted))
                p.drawText(QRectF(meter.left() - 2, rect.bottom(), meter.width() + 4, 19), Qt.AlignCenter, label)


class Equalizer(QFrame):
    changed = Signal(object)

    def __init__(self, player):
        super().__init__()
        self.setObjectName("equalizer")
        self.player = player
        self.channels, self.rate, self.maximum = 2, 48000, 20000
        self.path = ""
        self.bands = list(FLAT)
        self.index = 1
        layout = QGridLayout(self)
        layout.setContentsMargins(7, 6, 7, 7)
        layout.setSpacing(4)
        header = QHBoxLayout()
        self.enabled = QCheckBox("EQ")
        self.enabled.setChecked(True)
        self.enabled.setToolTip(tr("Apply EQ to playback and DAW transfers"))
        # Older clips store a render channel separately from the live monitor route.
        self.clip_channel = 0
        self.monitor = OutputChannel()
        add_options(self.monitor, ["Auto", "Stereo mix", "First pair", "Mono", "Mid", "Side", "Decode M/S", "Ambisonics ACN"])
        self.monitor.setCurrentIndex(self.monitor.findData(player.options.route))
        self.monitor.setAccessibleName(tr("Monitor"))
        self.monitor.setToolTip(tr("Monitor · Playback only"))
        self.monitor.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.monitor.view().setMinimumWidth(170)
        self.lock = button("lock", tr("Keep EQ when switching files"), 26)
        self.lock.setCheckable(True)
        reset = QPushButton(tr("Reset"))
        reset.setToolTip(tr("Reset all EQ bands"))
        reset.clicked.connect(self.reset)
        for widget in (self.enabled, self.lock, reset):
            header.addWidget(widget)
        header.addStretch(1)
        header.addWidget(self.monitor)
        layout.addLayout(header, 0, 0, 1, 4)
        self.graph = Response(self)
        layout.addWidget(self.graph, 1, 0, 1, 4)
        layout.setRowStretch(1, 1)
        self.band_enabled = QCheckBox(tr("Mode"))
        self.band_enabled.setToolTip(tr("Enable selected band"))
        self.band_enabled.toggled.connect(self.toggle_band)
        self.mode = QComboBox()
        add_options(self.mode, MODES)
        self.mode.setAccessibleName(tr("Filter mode"))
        self.mode.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
        self.mode.view().setMinimumWidth(126)
        self.mode.currentIndexChanged.connect(lambda: self.change_mode(self.mode.currentData()))
        layout.addWidget(self.band_enabled, 2, 0)
        layout.addWidget(self.mode, 3, 0)
        layout.setColumnStretch(0, 10)
        self.controls = []
        for i, (label, low, high, step, decimals) in enumerate(
            ((tr("Freq · Hz"), 20, 20000, 10, 0), (tr("Gain · dB"), -18, 18, 0.1, 1), ("Q", 0.1, 18, 0.1, 2))
        ):
            field = DragDoubleSpinBox()
            field.setDecimals(decimals)
            field.setRange(low, high)
            field.setSingleStep(step)
            field.setButtonSymbols(QAbstractSpinBox.NoButtons)
            field.setKeyboardTracking(False)
            field.setAccessibleName(label)
            field.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
            field.valueChanged.connect(self.edit)
            self.controls.append(field)
            title = QLabel((tr("Freq"), tr("Gain"), "Q")[i])
            title.setToolTip(label)
            layout.addWidget(title, 2, i + 1)
            layout.addWidget(field, 3, i + 1)
            layout.setColumnStretch(i + 1, (6, 5, 5)[i])
        self.hz, self.gain, self.q = self.controls
        self.select(self.index)
        self.setEnabled(False)
        self.enabled.toggled.connect(self.apply)
        self.monitor.currentIndexChanged.connect(lambda: self.set_route(self.monitor.currentData()))
        player.tick.connect(self.meter)
        player.playbackStateChanged.connect(self.state_changed)

    @property
    def mono_monitor(self):
        options = self.player.options
        return self.channels == 1 or self.clip_channel != 0 or bool(options.mute) or options.route in ("Mono", "Mid", "Side")

    def set_route(self, route):
        self.player.configure_monitor(replace(self.player.options, route=route))
        self.monitor.updateGeometry()
        self.graph.clear()

    def set_mute(self, channels):
        self.player.configure_monitor(replace(self.player.options, mute=channels))
        self.graph.clear()

    def meter(self):
        self.graph.monitor(self.player)

    def state_changed(self, playing):
        if not playing and not self.player.playing:
            # A short transient can reach EOF before the first 25 ms meter update.
            self.meter()
        self.graph.end_monitor(playing)

    def select(self, index):
        self.index = index
        band = self.bands[index]
        with QSignalBlocker(self.mode), QSignalBlocker(self.band_enabled):
            self.mode.setCurrentIndex(self.mode.findData(band.mode))
            self.band_enabled.setChecked(band.enabled)
        self.gain.setEnabled(band.mode not in CUTS)
        for field, value in zip(self.controls, (band.hz, band.gain, band.q)):
            with QSignalBlocker(field):
                field.setValue(value)
        self.graph.update()

    def update_band(self, band):
        self.bands[self.index] = band
        self.select(self.index)
        self.apply()

    def edit(self):
        self.update_band(Band(self.hz.value(), self.gain.value(), self.q.value(), self.mode.currentData()))

    def change_mode(self, mode):
        band = self.bands[self.index]
        self.update_band(replace(band, mode=mode, enabled=True, gain=0 if mode in CUTS else band.gain))

    def toggle_band(self, enabled):
        self.update_band(replace(self.bands[self.index], enabled=enabled))

    def reset(self):
        before = self.bands
        self.bands = list(FLAT)
        self.select(1)
        self.apply()
        if theme.signal:
            graph = self.graph
            graph.changed_bands.clear()
            graph.changed_bands.update(i for i, band in enumerate(FLAT) if i >= len(before) or band != before[i])
            if graph.changed_bands:
                graph.emphasis.to(0, motion.CONFIRM_MS, start=1., curve=QEasingCurve.InOutQuad)
            if self.index < len(before):
                for field, key in zip(self.controls, ("hz", "gain", "q")):
                    if getattr(before[self.index], key) != getattr(self.bands[self.index], key):
                        motion.emphasize(field)

    def load(self, path, rate, channels):
        self.player.live_controls = True
        self.setEnabled(True)
        self.channels, self.rate = channels, rate
        self.maximum = max(21, min(20000, int(rate * 0.49)))
        with QSignalBlocker(self.hz):
            self.hz.setMaximum(self.maximum)
        self.clip_channel = 0
        with QSignalBlocker(self.monitor):
            self.monitor.setCurrentIndex(self.monitor.findData(self.player.options.route))
        self.graph.clear()
        self.graph.changed_bands.clear()
        if path != self.path and not self.lock.isChecked():
            self.bands = list(FLAT)
            self.index = 1
        self.path = path
        self.select(self.index)
        self.apply()

    def restore_processing(self, settings):
        if settings["bands"]:
            self.bands = [Band(**band) for band in settings["bands"]]
        self.clip_channel = settings["channel"]
        with QSignalBlocker(self.enabled):
            self.enabled.setChecked(bool(settings["bands"]))
        self.select(0)
        self.apply()

    def apply(self):
        bands = tuple(self.bands) if self.enabled.isChecked() else ()
        settings = Processing(bands, self.clip_channel)
        self.player.processing = settings
        self.changed.emit(settings)
        self.graph.update()
