"""Source timeline for Loop Maker, sharing the browser's ruler, peaks and zoom controls."""
import numpy as np
from PySide6.QtCore import QPointF, QRect, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF, QValidator
from PySide6.QtWidgets import QApplication

from soundexplorer_core.loops import crossfade_gains
from soundexplorer_core.source_identity import normalize_path

from . import theme
from .i18n import tr
from .studio_controls import DragDoubleSpinBox
from .waveform import Waveform
from .waveform_render import badge


def draw_crossfade(p, plot, start, end, curve):
    """Sample just the visible part, keeping the gain scale across all channels."""
    left, right = max(plot.x(), start), min(plot.x() + plot.width(), end)
    if right <= left:
        return
    top, height = plot.y(), plot.height()
    p.save()
    p.setClipRect(plot)
    p.fillRect(left, top, right - left, height, QColor(255, 255, 255, 22))
    p.setRenderHint(QPainter.Antialiasing)
    # Bound work even when the fade spans millions of frames or extends off screen.
    xs = np.linspace(left, right, 65)
    gains = crossfade_gains(curve, (xs - start) / (end - start))
    lines = []
    for gain in gains:
        ys = top + 1 + (1 - gain) * (height - 2)
        lines.append(QPolygonF([QPointF(x, y) for x, y in zip(xs, ys)]))
    fade_ink = theme.SIGNAL_FADE if theme.signal else theme.WAVE_CROSSFADE
    for color, weight in ((QColor(0, 0, 0, 155 if theme.signal else 105), 3), (QColor(fade_ink), 1.5)):
        p.setPen(QPen(color, weight))
        for line in lines:
            p.drawPolyline(line)
    p.restore()


class CutPoint(DragDoubleSpinBox):
    """Display seconds without quantizing edits or stored frame positions."""

    def __init__(self, low, high, rate):
        super().__init__()
        self.rate = rate
        self.setDecimals(0)
        self.setKeyboardTracking(False)
        self.setRange(low, high)
        self.setSuffix(" s")
        self.setSingleStep(max(1, round(self.rate / 10)))
        self.setFixedWidth(self.fontMetrics().horizontalAdvance(self.textFromValue(self.maximum()) + self.suffix()) + 40)

    def textFromValue(self, value):
        return f"{value / self.rate:.1f}"

    def valueFromText(self, text):
        value = text.removesuffix(self.suffix()).strip().replace(",", ".")
        if value == self.textFromValue(self.value()) and not self.lineEdit().isModified():
            return self.value()
        try:
            return round(float(value) * self.rate)
        except (ValueError, OverflowError):
            return self.value()

    def validate(self, text, pos):
        value = text.removesuffix(self.suffix()).strip().replace(",", ".")
        if value in ("", "."):
            return QValidator.Intermediate, text, pos
        if not value.replace(".", "", 1).isdigit():
            return QValidator.Invalid, text, pos
        frames = self.valueFromText(text)
        state = QValidator.Acceptable if self.minimum() <= frames <= self.maximum() else QValidator.Intermediate
        return state, text, pos


class LoopWaveform(Waveform):
    changing = Signal(object)
    changed = Signal(object)
    cursorMoved = Signal(object)

    def ruler_label(self, frame, rate, precise):
        # Change units before adjacent ticks would display the same rounded value.
        span = self.timeline.span / rate
        if span < 0.003:
            return f"{frame:,} fr"
        if span < max(1, self.width() / 600):
            return f"{frame * 1000 / rate:.1f} ms"
        return loop_timecode(frame, rate)

    def __init__(self, parent):
        self.loaded = False
        self.loop = None
        self.cue = None
        super().__init__(parent)
        self.setAccessibleName(tr("Loop source waveform"))
        self.setToolTip(tr("Click to place the playhead or drag on the ruler · Space to play or stop\n"
                        "Drag IN or OUT to trim · Drag inside to move · Wheel to zoom · Middle drag to pan"))
        self.setMinimumHeight(130)
        self.setFocusPolicy(Qt.StrongFocus)
        self.lo, self.hi = parent.lo, parent.hi
        take, w = parent.take, parent.w
        self.reverse = take["reverse"]
        source = w.wav
        self.loaded = bool(w._loaded_fp and normalize_path(w._loaded_fp) == normalize_path(take["path"])
                           and source.timeline.frames == take["frames"] and source.n_bins > 1
                           and w._audition._loaded_source == parent.source)
        self.load_summary([], take["rate"], take["frames"] / take["rate"], take["path"],
                          colors=source._colors if self.loaded else None, frames=take["frames"])
        if self.loaded:
            self._channel_envelopes = source._channel_envelopes
        self.show_loop(parent.current)
        self.fit_selection()

    def _place_channel_buttons(self):
        # Channel routing stays with the main transport.
        for control in self.channel_buttons:
            control.hide()

    def _view_changed(self):
        super()._view_changed()
        if self.timeline.frames and not self._reader.closed and (
            not self.loaded or self.timeline.span == self.timeline.frames
            and self.n_bins < min(self.timeline.frames, round(self.width() * self.devicePixelRatioF()))
        ):
            self._debounce.start()

    def _detail_ready(self, generation, peaks):
        if generation == self._reader.generation and self.timeline.span == self.timeline.frames:
            self._channel_envelopes = [(ch, -ch) for ch in peaks]
            self.loaded = True
        super()._detail_ready(generation, peaks)

    def _detail_failed(self, generation, error):
        if generation == self._reader.generation:
            self.loaded = True
        super()._detail_failed(generation, error)

    def show_loop(self, loop, *, reveal=False):
        if self.cue is not None:
            self.cue = max(loop.origin, min(self.cue, loop.end - 1))
        self.loop = loop
        self.timeline.select(loop.start, loop.end)
        if reveal and (loop.start < self.timeline.start or loop.end > self.timeline.end):
            self.fit_selection()
        self.sync_cursor()
        self.update()

    def sync_cursor(self):
        if not self._is_playing:
            frame = self.cue
            if frame is None:
                frame = self.loop.end - 1 if self.reverse else self.loop.origin
            self.set_pos(frame / self.timeline.frames)

    @property
    def positioning(self):
        return self._mode in ("seek", "left", "right", "move")

    def _cursor_at(self, x):
        # The head overlap is already mixed into the tail of the processed loop.
        frame = self.timeline.frame(x, self.width())
        return max(self.loop.origin, min(frame, self.loop.end - 1))

    def paintEvent(self, event):
        super().paintEvent(event)
        v = self.timeline
        if not self.loop or not v.selection:
            return
        width, top = self.width(), self.ruler_height
        start, end = v.selection
        left, right = v.pixel(start, width), v.pixel(end, width)
        with QPainter(self) as p:
            p.setFont(theme.numeric_font(self))
            text = QColor(theme.WAVE_TEXT)
            accent = QColor(theme.highlight if theme.graphite or theme.signal else theme.DEFAULT_ACCENT)
            for lo, hi in ((0, self.lo), (self.hi, v.frames)):
                a, b = max(0, v.pixel(lo, width)), min(width, v.pixel(hi, width))
                if b > a:
                    shade = QColor(theme.CANVAS)
                    shade.setAlpha(155)
                    p.fillRect(a, top, b - a, self.plot_height, shade)
            fade = self.loop.fade
            head_end, tail_start = v.pixel(start + fade, width), v.pixel(end - fade, width)
            if fade:
                plot = QRect(0, top, width, self.plot_height)
                draw_crossfade(p, plot, left, max(left + 1, head_end), self.loop.curve)
                draw_crossfade(p, plot, min(right - 1, tail_start), right, self.loop.curve)
            fm = p.fontMetrics()
            for label, x, inner, align_right in (("IN", left, head_end, False), ("OUT", right, tail_start, True)):
                if not 0 <= x <= width:
                    continue
                size = fm.horizontalAdvance(label) + 12
                offset = x - size - 3 if align_right else x + 3
                # Prefer the outside of the cut. Near a viewport edge, clear short fades on the inside.
                outside = x + 5 if align_right else x - size - 3
                if fade and 0 <= outside <= width - size:
                    offset = outside
                elif tail_start - head_end >= 2 * size + 12 and abs(inner - x) <= 2 * size:
                    offset += inner - x
                y = top + 3
                if right - left < size * 2 + 12 and align_right:
                    y = self.height() - fm.height() - 8
                rect = QRect(max(0, min(width - size, offset)), y, size, fm.height() + 4)
                badge(p, rect, label, text, active=True)
                p.fillRect(rect.left(), rect.bottom(), rect.width(), 2, accent)
            if not self.loaded and self.detail is None:
                p.setPen(text)
                p.drawText(self.rect(), Qt.AlignCenter, tr("Loading waveform…"))

    def _hit(self, x):
        left, right = (self.timeline.pixel(f, self.width()) for f in self.timeline.selection)
        if min(abs(x - left), abs(x - right)) <= 8:
            return "left" if abs(x - left) <= abs(x - right) else "right"
        return "move" if left < x < right else None

    def mousePressEvent(self, event):
        if event.button() == Qt.MiddleButton:
            super().mousePressEvent(event)
        elif event.button() == Qt.LeftButton:
            self._press = event.position().toPoint()
            self._mode = self._hit(self._press.x())
            self._previous = self.timeline.selection
            self._dragged = False
            if self._mode and self._press.y() < self.ruler_height:
                self._mode = "seek"
                self.setCursor(Qt.CrossCursor)
                self.set_pos(self._cursor_at(self._press.x()) / self.timeline.frames)

    def _is_drag(self, x):
        # Allow precise handle edits while filtering accidental motion on a click.
        threshold = QApplication.startDragDistance() if self._mode == "move" else 2
        return self._dragged or abs(x - self._press.x()) >= threshold

    def _drag(self, x):
        a, b = self._previous
        delta = round((x - self._press.x()) * self.timeline.span / max(1, self.width()))
        minimum = max(2, self.loop.fade * (3 if self.loop.bridge is not None else 2))
        if self._mode == "left":
            a = max(self.lo, min(a + delta, b - minimum))
        elif self._mode == "right":
            b = min(self.hi, max(b + delta, a + minimum))
        else:
            shift = max(self.lo - a, min(delta, self.hi - b))
            a, b = a + shift, b + shift
        self.timeline.select(a, b)
        self.changing.emit((a, b))
        self.update()

    def mouseMoveEvent(self, event):
        if self._mode == "pan":
            super().mouseMoveEvent(event)
            return
        self._hx = event.position().toPoint().x()
        if self._mode == "seek":
            self.set_pos(self._cursor_at(self._hx) / self.timeline.frames)
        elif self._mode:
            if self._is_drag(self._hx):
                self._dragged = True
                if self._mode == "move":
                    self.setCursor(Qt.ClosedHandCursor)
                self._drag(self._hx)
        else:
            hit = self._hit(self._hx)
            if hit and event.position().y() < self.ruler_height:
                self.setCursor(Qt.CrossCursor)
            else:
                self.setCursor(Qt.OpenHandCursor if hit == "move" else Qt.SizeHorCursor if hit else Qt.ArrowCursor)
        self.update()

    def mouseReleaseEvent(self, event):
        if self._mode == "pan":
            super().mouseReleaseEvent(event)
        elif self._mode and event.button() == Qt.LeftButton:
            x = event.position().toPoint().x()
            editing = self._mode != "seek" and self._is_drag(x)
            if editing:
                self._drag(x)
            self._mode = None
            self.unsetCursor()
            if editing:
                self.changed.emit(self.timeline.selection)
            else:
                self.cue = self._cursor_at(x)
                self.set_pos(self.cue / self.timeline.frames)
                self.cursorMoved.emit(self.cue)

    def wheelEvent(self, event):
        if not self._mode:
            super().wheelEvent(event)


def loop_timecode(frame, rate):
    minutes, ticks = divmod(round(frame * 10 / rate), 600)
    return f"{minutes:02}:{ticks // 10:02}.{ticks % 10}"
