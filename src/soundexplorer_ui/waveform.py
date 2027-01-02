"""Interaction and lifecycle for the waveform preview."""

import os

import numpy as np
from PySide6.QtCore import QEasingCurve, QMimeData, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDrag, QFontMetrics, QPainter
from PySide6.QtWidgets import QApplication, QPushButton, QVBoxLayout, QWidget

from soundexplorer_core.analysis import multichannel_waveform_envelope
from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_services.file_tasks import RegionDrag
from soundexplorer_services.waveform_detail import DetailReader

from . import motion, theme
from .i18n import tr
from .timeline import Timeline
from .waveform_render import (
    _waveform_amplitude_for_pixels as _waveform_amplitude_for_pixels,
)
from .waveform_render import (
    _waveform_arrays as _waveform_arrays,
)
from .waveform_render import (
    _waveform_channel_arrays,
    draw_waveform,
    render_layer,
)
from .waveform_render import (
    _waveform_colors_for_pixels as _waveform_colors_for_pixels,
)


class Waveform(QWidget):
    playingChanged = Signal(bool)
    transferStatus = Signal(str)
    detailError = Signal(str)
    spot = Signal(float)
    takeClicked = Signal(int)
    selectionChanged = Signal(float, float)
    zoomChanged = Signal(float)
    viewChanged = Signal()
    dragRequested = Signal(float, float)
    delivered = Signal(object, object)
    muteChanged = Signal(tuple)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._transfer_dir = str(RuntimePaths.discover().transfer)
        self._transfer = None
        self.drag_take = None
        self.candidates = ()
        self.whole_file = False
        self._reader = DetailReader(self)
        self._reader.ready.connect(self._detail_ready)
        self._reader.failed.connect(self._detail_failed)
        self._debounce = QTimer(self, singleShot=True, interval=90)
        self._debounce.timeout.connect(self._request_detail)
        self.channel_buttons = []
        for index, side in enumerate(("left", "right"), start=1):
            button = QPushButton(side[0].upper(), self)
            button.setObjectName("waveChannel")
            button.setAccessibleName(tr("Mute {0} channel", side))
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda checked, channel=index: self._mute(channel if checked else 0))
            self.channel_buttons.append(button)
        self.retry = QPushButton(tr("Retry preview"), self)
        self.retry.hide()
        layout = QVBoxLayout(self)
        layout.addWidget(self.retry, 0, Qt.AlignCenter)
        self.setMinimumHeight(106)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.ClickFocus)
        self.drag_hint = motion.Tween(self)
        self.edge_hint = motion.Tween(self)
        self.edit_hint = motion.Tween(self)
        self.clear()

    def _reset_hints(self):
        self._clear_pointer_hints()
        self.edit_ranges = self.edit_edges = self.removed_edges = ()
        self.edit_hint.snap()

    def _clear_pointer_hints(self):
        self.hint_range = self.hint_edge = self._edge_target = None
        self.drag_phase = ""
        if self.drag_hint.running or self.drag_hint.level:
            self.drag_hint.snap()
        if self.edge_hint.running or self.edge_hint.level:
            self.edge_hint.snap()

    def _hint(self, bounds=None, phase="", edge=None):
        if phase != self.drag_phase or (bounds and bounds != self.hint_range):
            self.drag_phase = phase
            if bounds:
                self.hint_range = bounds
            self.drag_hint.to(1 if bounds else 0, 100)
        if edge != self._edge_target:
            self._edge_target = edge
            if edge:
                self.hint_edge = edge
            self.edge_hint.to(1 if edge else 0, 80)

    def take_edit(self, before, after):
        old = {(t.start, t.end) for t in before}
        new = {(t.start, t.end) for t in after}
        removed = {f for pair in old - new for f in pair}
        added = {f for pair in new - old for f in pair}
        self.edit_ranges = new - old
        self.edit_edges = added - removed
        self.removed_edges = removed - added
        self.edit_hint.to(0, motion.EDIT_MS, start=1, curve=QEasingCurve.InOutQuad)

    def _mute(self, channel):
        self._reflect_mute(channel)
        self.muteChanged.emit((channel,) if channel else ())
        self._invalidate_waveform_layer()

    def _reflect_mute(self, channel):
        for index, button in enumerate(self.channel_buttons, start=1):
            button.setChecked(index == channel)
            side = "left" if index == 1 else "right"
            button.setToolTip(tr("Restore stereo") if index == channel else tr("Mute {0} · Center the other channel", side))

    def _place_channel_buttons(self):
        lanes = len(self.detail) if self.detail is not None else self.channel_count
        for i, button in enumerate(self.channel_buttons):
            if lanes == 2:
                size = max(23, button.fontMetrics().height() + 3)
                button.setGeometry(3, self.ruler_height + round(i * self.plot_height / 2) + 3, size, size)
            button.setVisible(lanes == 2)

    def clear(self):
        self._reset_hints()
        self.take_ranges = []
        self.current_take_index = -1
        self.sync_frame = None
        self.retry.hide()
        self._reflect_mute(0)
        self.candidates = ()
        if self._transfer:
            self._transfer.cancel()
        self.timeline = Timeline()
        self._pos = 0.0
        self._hx = -1
        self._channel_envelopes = []
        self._colors = []
        self._auto_regions = []
        self._src_path = self._src_name = ""
        self._raw_data = None
        self._mode = None
        self._vzoom = 1.0
        self.set_playing(False)
        self._view_changed()

    @property
    def ruler_height(self):
        return QFontMetrics(theme.numeric_font(self)).height() + 6

    @property
    def plot_height(self):
        return max(1, self.height() - self.ruler_height)

    @property
    def vzoom(self):
        return self._vzoom

    @vzoom.setter
    def vzoom(self, value):
        self._vzoom = round(max(1.0, min(20.0, value)), 1)
        self.zoomChanged.emit(self._vzoom)
        self._invalidate_waveform_layer()

    @property
    def auto_regions(self):
        return () if self.whole_file else self._auto_regions

    @property
    def channel_count(self):
        return len(self._channel_envelopes)

    @property
    def n_bins(self):
        return len(self._channel_envelopes[0][0]) if self._channel_envelopes else 0

    def set_transfer_dir(self, d):
        self._transfer_dir = d

    def set_playing(self, playing):
        self._is_playing = playing
        self.playingChanged.emit(playing)
        self.update()

    def load(self, data, sr, dur, name="", colors=None, regions=None):
        self.load_summary(multichannel_waveform_envelope(data, 2400), sr, dur, name, colors, regions, frames=len(data))
        self._raw_data = data
        if not os.path.isfile(name):
            self._src_path = ""

    def load_summary(self, peaks, sr, dur, name="", colors=None, regions=None, *, frames=None):
        self._reset_hints()
        self.take_ranges = []
        self.current_take_index = -1
        self.sync_frame = None
        self.retry.hide()
        self.candidates = ()
        if self._transfer:
            self._transfer.cancel()
        self._reflect_mute(0)
        self.timeline = Timeline(round(sr * dur) if frames is None else frames, sr)
        self._channel_envelopes = _waveform_channel_arrays(peaks) or [(np.zeros(1), np.zeros(1))]
        self._colors = colors if colors is not None and len(colors) else [(120, 120, 120)]
        self._auto_regions = regions if regions is not None else []
        self._raw_data = None
        self._src_path = str(name)
        self._src_name = os.path.basename(name)
        self._pos = 0.0
        self._hx = -1
        self._mode = None
        self.set_playing(False)
        self.vzoom = 1
        self._view_changed()

    def set_waveform(self, envelope):
        channels = _waveform_channel_arrays(envelope)
        if channels:
            self._channel_envelopes = channels
            self._invalidate_waveform_layer()

    def set_analysis(self, colors=None, regions=None):
        if colors is not None and len(colors):
            self._colors = colors
            self._invalidate_waveform_layer()
        if regions is not None:
            if not self._transfer:
                self._clear_pointer_hints()
            self.edit_hint.snap()
            self._auto_regions = regions
        self.update()

    def reset_analysis(self):
        self.set_analysis([(120, 120, 120)], [])

    def set_pos(self, r):
        view = self.timeline
        width = self.width()
        old = view.pixel(round(self._pos * view.frames), width)
        self._pos = max(0.0, min(1.0, r))
        new = view.pixel(round(self._pos * view.frames), width)
        if new == old:
            return
        # A ruler label can reappear far beyond the tip. Only graphite changes
        # the waveform between two cursor positions as the audio plays.
        self.update(0, 0, width, self.ruler_height)
        if theme.graphite:
            left, right = max(0, min(old, new) - 8), min(width, max(old, new) + 9)
            if right > left:
                self.update(left, self.ruler_height, right - left, self.plot_height)
        else:
            for x in (old, new):
                if 0 <= x <= width:
                    self.update(x - 8, self.ruler_height, 17, self.plot_height)

    def _view_changed(self):
        if not self._transfer:
            self._clear_pointer_hints()
        self._reader.invalidate()
        self._debounce.stop()
        self.detail = None
        view = self.timeline
        if view.span and view.span < view.frames and (self._src_path or self._raw_data is not None):
            if self.n_bins * view.span < self.width() * self.devicePixelRatioF() * view.frames:
                self._debounce.start()
        self._invalidate_waveform_layer()
        self.viewChanged.emit()

    def _request_detail(self):
        v = self.timeline
        self._reader.request(
            self._src_path, self._raw_data, v.start, v.end, max(1, round(self.width() * self.devicePixelRatioF()))
        )

    def _detail_ready(self, generation, peaks):
        if generation == self._reader.generation:
            self.detail = peaks
            self._invalidate_waveform_layer()

    def _detail_failed(self, generation, error):
        if generation == self._reader.generation:
            self.detailError.emit(tr("Waveform detail unavailable · ") + error)

    def _invalidate_waveform_layer(self):
        self._place_channel_buttons()
        self._waveform_layer = None
        self._layer_theme = None
        self._signal_spectral = False
        self._signal_tint = None
        self.update()

    def _render_waveform_layer(self):
        dpr = self.devicePixelRatioF()
        # A retained preview (Loop Maker, etc.) can outlive a palette change.
        palette = (theme.CANVAS, theme.highlight if theme.signal else None)
        if (
            self._waveform_layer is None
            or self._layer_theme != palette
            or self._waveform_layer.devicePixelRatio() != dpr
            or self._waveform_layer.height() != round(self.plot_height * dpr)
            or self._waveform_layer.width() != round(self.width() * dpr)
        ):
            self._waveform_layer = render_layer(self)
            self._layer_theme = palette
            self._signal_tint = None
        return self._waveform_layer

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._view_changed()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            draw_waveform(self, painter)

    def selection_range(self):
        if self.timeline.selection:
            a, b = self.timeline.selection
            return a / self.timeline.frames, b / self.timeline.frames
        return None

    def select_frames(self, start, end):
        if not self._transfer:
            self._clear_pointer_hints()
        self.timeline.select(start, end)
        self.selectionChanged.emit(*(self.selection_range() or (-1.0, -1.0)))
        self.viewChanged.emit()
        self.update()

    def clear_selection(self):
        self.select_frames(0, 0)

    def cancel_selection(self):
        self._hint()
        if self._transfer:
            self._transfer.cancel()
            return True
        if self._mode == "pan" or (not self._mode and not self.timeline.selection):
            return False
        self._mode = None
        self.clear_selection()
        self.unsetCursor()
        return True

    def fit_selection(self):
        self.timeline.fit_selection()
        self._view_changed()

    def fit_all(self):
        self.timeline.view(0, self.timeline.frames)
        self._view_changed()

    def wheelEvent(self, event):
        view = self.timeline
        if not view.frames:
            return
        delta = event.angleDelta()
        steps = (delta.y() or delta.x()) / 120
        if not steps:
            return
        if event.modifiers() & Qt.ControlModifier:
            self.vzoom += steps * max(0.2, self.vzoom * 0.15)
        else:
            if event.modifiers() & Qt.ShiftModifier or delta.x():
                view.view(view.start - steps * max(1, view.span * 0.12), view.span)
            else:
                view.zoom(1.6**steps, event.position().x() / max(1, self.width()))
            self._view_changed()
        event.accept()

    def _edge_hit(self, x):
        view = self.timeline
        if view.selection:
            left, right = (view.pixel(f, self.width()) for f in view.selection)
            if min(abs(x - left), abs(x - right)) <= min(6, max(1, (right - left) // 3)):
                return "left" if abs(x - left) < abs(x - right) else "right"
        return None

    def _drag_target(self, point):
        # The ruler is separate. Only the bottom fifth of the plot starts a DAW drag.
        if point.y() < self.height() - self.plot_height // 5:
            return None
        view = self.timeline
        width = self.width()
        if view.selection:
            # Match the painted overlay, including selections narrower than one pixel.
            left, right = (view.pixel(frame, width) for frame in view.selection)
            if left <= point.x() < max(left + 1, right):
                return view.selection
        if self.whole_file:
            return None if view.selection else (0, view.frames)
        hit = view.start + point.x() * view.span / width
        for i, (a, b) in enumerate(self._auto_regions):
            start, end = round(a * view.frames), round(b * view.frames)
            if start <= hit < end:
                return self.take_ranges[i] if i < len(self.take_ranges) else (start, end)
        return None

    def mousePressEvent(self, event):
        v = self.timeline
        if not v.frames or event.button() not in (Qt.MiddleButton, Qt.LeftButton):
            return
        self._press = event.position().toPoint()
        self._anchor = v.frame(self._press.x(), self.width())
        self._previous = v.selection
        if event.button() == Qt.MiddleButton:
            self._hint()
            self._mode = "pan"
            self._origin = v.start
            self.setCursor(Qt.ClosedHandCursor)
            return
        # Latch the action on press so crossing the strip or another range never switches it.
        self._force_select = bool(event.modifiers() & Qt.ShiftModifier)
        if self._force_select:
            self._hint()
            self._mode = "select"
            self.setCursor(Qt.CrossCursor)
            return
        self._drag_range = self._drag_target(self._press)
        if self._drag_range:
            self._hint(self._drag_range, "pressed")
            self._mode = "drag"
            self.setCursor(Qt.ClosedHandCursor)
        else:
            self._mode = self._edge_hit(self._press.x()) or "select"
            self._hint(edge=self._mode if self._mode in ("left", "right") else None)

    def _click(self):
        if self.take_ranges and not self.whole_file and not self._force_select:
            for i, (a, b) in enumerate(self._auto_regions):
                if round(a * self.timeline.frames) <= self._anchor < round(b * self.timeline.frames):
                    self.takeClicked.emit(i)
                    return
        if self._previous:
            self.clear_selection()
            return
        if not self._force_select and not self.whole_file:
            for start, end in self.candidates:
                if start <= self._anchor < end:
                    self.select_frames(start, end)
                    return
        self.spot.emit(self._anchor / self.timeline.frames)

    def _move_selection(self, x):
        v = self.timeline
        frame = v.frame(x, self.width())
        if self._mode == "left":
            v.select(min(frame, self._previous[1] - 1), self._previous[1])
        elif self._mode == "right":
            v.select(self._previous[0], max(frame, self._previous[0] + 1))
        else:
            v.select(self._anchor, frame)

    def mouseMoveEvent(self, event):
        point = event.position().toPoint()
        self._hx = point.x()
        if self._mode == "pan":
            v = self.timeline
            v.view(self._origin - (point.x() - self._press.x()) * v.span / self.width(), v.span)
            self._view_changed()
        elif event.buttons() & Qt.LeftButton:
            if self._mode == "drag" and (point - self._press).manhattanLength() >= QApplication.startDragDistance():
                self._mode = None
                self.unsetCursor()
                self._start_real_drag(*self._drag_range)
            elif self._mode in ("select", "left", "right"):
                self._move_selection(point.x())
        else:
            cursor = Qt.CrossCursor
            target = edge = None
            if not event.modifiers() & Qt.ShiftModifier:
                if target := self._drag_target(point):
                    cursor = Qt.OpenHandCursor
                elif edge := self._edge_hit(point.x()):
                    cursor = Qt.SizeHorCursor
            if not self._transfer:
                self._hint(target, "hover" if target else "", edge)
            self.setCursor(cursor)
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MiddleButton and self._mode == "pan":
            self._mode = None
            self.unsetCursor()
            return
        if event.button() != Qt.LeftButton:
            return
        self._hint()
        if self._transfer:
            self._transfer.cancel()
        if self._mode not in ("select", "left", "right", "drag"):
            return
        x = event.position().toPoint().x()
        if self._mode == "drag" or x == self._press.x():
            self.timeline.selection = self._previous
            self._click()
        else:
            self._move_selection(x)
            self.select_frames(*(self.timeline.selection or (0, 0)))
        self._mode = None
        self.unsetCursor()
        self.update()

    def leaveEvent(self, event):
        self._hx = -1
        if not self._mode and not self._transfer:
            self._hint()
        self.update()

    def _start_real_drag(self, start, end):
        if not self.isEnabled() or (self._raw_data is None and not self._src_path):
            return
        if self._transfer is not None:
            return
        self._mode = None
        self._transfer = RegionDrag(
            self._src_path,
            self._src_name,
            self._raw_data,
            self.timeline.rate,
            self._transfer_dir,
            start,
            end,
            frames=self.timeline.frames,
            processing=getattr(self, "processing", None),
            take=self.drag_take() if self.drag_take and self._src_path else None,
        )
        self._transfer.prepared.connect(self._transfer_ready)
        self._transfer.finished.connect(self._transfer_finished)
        self._hint((start, end), "preparing")
        self.transferStatus.emit(tr("Preparing region…"))
        self._transfer.start()

    @property
    def transfer_job(self):
        return self._transfer

    def pause_reads(self):
        self._debounce.stop()
        self._reader.invalidate()

    def stop_reads(self, shutdown=None):
        self._debounce.stop()
        self._reader.close(shutdown)
        if self._transfer:
            self._transfer.cancel()

    def close_transfer(self):
        if not self._reader.closed:
            self.stop_reads()
        task, self._transfer = self._transfer, None
        if task:
            task.cancel()
            task.wait()

    def _transfer_ready(self):
        task = self._transfer
        if not task or task is not self.sender():
            return
        if (
            not self.isEnabled()
            or task.cancelled
            or task.source != self._src_path
            or not QApplication.mouseButtons() & Qt.LeftButton
        ):
            task.cancel()
            return
        task.dragging = True
        accepted = False
        try:
            self.dragRequested.emit(task.start_ratio, task.end_ratio)
            drag = QDrag(self)
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(task.output))])
            drag.setMimeData(mime)
            self._hint(self.hint_range, "ready")
            self.transferStatus.emit(tr("Region ready · Drop into your DAW"))
            accepted = drag.exec(Qt.CopyAction) == Qt.CopyAction
        except RuntimeError as error:
            task.error = str(error)
        finally:
            task.finish_drag(accepted)

    def _transfer_finished(self):
        task = self._transfer
        if not task or task is not self.sender():
            return
        self._transfer = None
        self._hint()
        if task.error:
            self.transferStatus.emit(tr("Transfer failed · {0}", task.error))
        elif task.accepted:
            self.delivered.emit([task.source], [task.output])
            self.transferStatus.emit(tr("Transferred {0}", task.output.name))
        else:
            self.transferStatus.emit(tr("Transfer cancelled"))


# ═══════════════════════════════════════════════════════════════
#  DELEGATES
