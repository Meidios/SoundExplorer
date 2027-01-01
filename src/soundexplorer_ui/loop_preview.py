"""Loop Maker seam inspection and isolated, streaming audition."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import soundfile as sf
from PySide6.QtCore import QLineF, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from soundexplorer_core.loop_analysis import assess
from soundexplorer_core.loops import check_source, preview_program
from soundexplorer_core.source_identity import same_file_version
from soundexplorer_core.studio import processing, validate_take
from soundexplorer_services.player import Player

from . import theme
from .i18n import tr
from .loop_waveform import draw_crossfade
from .waveform_render import badge


def inspect_join(take, source, current, other, radius, unscored, worker):
    path = Path(take["path"])
    before = path.stat()
    check_source(source, before)
    with sf.SoundFile(path) as reader:
        validate_take(take, reader)
        scores = {}
        for loop in unscored:
            worker.check()
            scores[loop] = assess(reader, loop)
        size = min(radius, current.frames, other.frames, max(1, 2_000_000 // reader.channels))
        reverse = take["reverse"]

        worker.check()
        left = current.read(reader, 0 if reverse else current.frames - size, size)
        right = other.read(reader, other.frames - size if reverse else 0, size)
        if reverse:
            left, right = left[::-1], right[::-1]
        result = np.concatenate((left, right))
    if not same_file_version(before, path.stat()):
        raise ValueError(tr("Recording changed during inspection."))
    return scores, result


class SeamView(QWidget):
    """All source channels share one time scale and one amplitude reference."""
    def __init__(self, zoom, channels):
        super().__init__()
        self.zoom = zoom
        self.setMinimumHeight(min(288, max(132, channels * 32)))
        self.setAccessibleName(tr("Loop waveform at the join"))
        self.setToolTip(tr("Crossfaded loop at the join, before EQ and output gain. Wheel to zoom."))
        self.data = None
        self.error = ""

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta:
            index = self.zoom.currentIndex() + (-1 if delta > 0 else 1)
            self.zoom.setCurrentIndex(max(0, min(self.zoom.count() - 1, index)))
            event.accept()
        else:
            event.ignore()

    def paintEvent(self, _event):
        with QPainter(self) as p:
            p.fillRect(self.rect(), QColor(theme.CANVAS))
            if self.data is None:
                p.setPen(QColor(theme.WAVE_TEXT))
                p.drawText(self.rect(), Qt.AlignCenter, self.error or tr("Inspecting join…"))
                return
            data, fade_left, fade_right, curve = self.data
            width, height = self.width(), self.height()
            size, channels = data.shape
            peak = max(.001, float(abs(data).max()))
            p.setFont(theme.numeric_font(self))
            if size > width * 2:
                bins = np.arange(width) * size // width
                low = np.minimum.reduceat(data, bins, axis=0)
                high = np.maximum.reduceat(data, bins, axis=0)
            for channel in range(channels):
                top = round(height * channel / channels)
                bottom = round(height * (channel + 1) / channels)
                y = (top + bottom) / 2
                scale = max(1, bottom - top - 4) * .46 / peak
                p.setPen(QColor(theme.WAVE_GRID))
                p.drawLine(0, top, width, top)
                p.drawLine(QLineF(0, y, width, y))
                p.setPen(QColor(theme.SIGNAL_SAMPLES) if theme.signal else QColor(*theme.ACCENT_RGB))
                if size > width * 2:
                    upper = y - high[:, channel] * scale
                    lower = y - low[:, channel] * scale
                    p.drawLines([QLineF(x, upper[x], x, lower[x] + 1) for x in range(width)])
                else:
                    p.setRenderHint(QPainter.Antialiasing)
                    p.drawPolyline(QPolygonF([QPointF((i + .5) * width / size, y - float(v) * scale)
                                              for i, v in enumerate(data[:, channel])]))
                    p.setRenderHint(QPainter.Antialiasing, False)
            join = round(width / 2)
            if fade_left:
                span = max(1, round(width * fade_left / size))
                draw_crossfade(p, self.rect(), join - span, join, curve)
            if fade_right:
                span = max(1, round(width * fade_right / size))
                draw_crossfade(p, self.rect(), join, join + span, curve)
            join_ink = theme.colors.ink if theme.signal else theme.GRAPHITE_CURSOR if theme.graphite else theme.WAVE_TEXT
            p.setPen(QPen(QColor(join_ink), 2 if theme.signal else 1))
            p.drawLine(join, 0, join, height)
            # Keep channel names legible even when zoomed into a long fade.
            metrics = p.fontMetrics()
            if channels > 1 and height // channels >= metrics.height():
                for channel in range(channels):
                    label = ("L", "R")[channel] if channels == 2 else str(channel + 1)
                    top = round(height * channel / channels)
                    rect = QRect(2, top + 1, metrics.horizontalAdvance(label) + 8, metrics.height())
                    badge(p, rect, label, QColor(theme.WAVE_TEXT))


class PreviewSession:
    """Pause the workspace, borrowing its device only on Play (including exclusive drivers)."""
    def __init__(self, w, dialog):
        self.w = w
        self.dialog = dialog
        self.player = None
        self.borrowed_output = False
        self.resume = w.player.playing
        self.path = w._loaded_fp
        self.follow = w.regions.active
        self.frame = w.player.current_frame
        self.w.regions.cancel()
        if self.resume:
            w.player.pause()
            self.frame = w.player.current_frame

    def borrow(self, tick=None, *, cursor=None, reuse_output=False, status=None):
        if self.player is None:
            main = self.w.player
            self.player = Player(self.dialog)
            self.player.configure_output(main._device, main._blocksize)
            self.borrowed_output = reuse_output and self.player.take_idle_output(main)
            if not self.borrowed_output:
                main._kill()
            self.player.vol = main.vol
            self.player.status.connect(status if status is not None else self.dialog.message.setText)
            if tick:
                self.player.tick.connect(tick)
            if cursor:
                self.player.watch_cursor(cursor)
            self.player.stopped.connect(self.dialog.stop)
        p = self.player
        p.pause()
        return p

    def stop(self):
        if self.player:
            self.player.stop()

    def close(self):
        if self.player:
            if self.borrowed_output:
                self.w.player.take_idle_output(self.player)
            self.player.close()
            self.player = None
        if self.path and self.path == self.w._loaded_fp and not self.w._preview.pending:
            if self.resume:
                if self.w._audition._loaded_source:
                    try:
                        check_source(self.w._audition._loaded_source, Path(self.path).stat())
                    except (ValueError, OSError):
                        self.w._on_stopped()
                        self.w.statusBar().showMessage(tr("Playback paused. Reload the changed recording."), 5000)
                        return
                if not self.w.player.play(self.frame):
                    self.w._on_stopped()
                    return
            if self.follow:
                self.w.regions.follow()


class LoopAudition(PreviewSession):
    def __init__(self, w, dialog):
        # Unlike the layer editor, Loop Maker ends the main audition permanently.
        w._stop()
        super().__init__(w, dialog)

    def play(self, take, source, rows, cursor, shuffle_seed):
        p = self.borrow(cursor=self.tick)
        loops = [self.dialog.loops[i] for i in rows]
        program, start = preview_program(loops, source, take["reverse"], cursor, shuffle_seed=shuffle_seed)
        self.program = program
        self.rows = rows
        self.set_round(start // program.round_frames)
        info = SimpleNamespace(frames=program.frames, channels=take["channels"], samplerate=take["rate"])
        if not p.load(take["path"], file_info=info):
            return False
        p.configure_monitor(replace(self.w.player.options, reverse=take["reverse"], skip=False, match=False, length=0))
        p.processing = processing(take)
        p.speed = take["speed"]
        p.clip_gain = 10 ** (take["gain"] / 20)
        p.loop = True
        p.set_program(program)
        return p.play(start, exact_frame=True)

    def row_order(self, number):
        indices = self.program.order(number % self.program.rounds)
        if self.program.reverse:
            return [self.rows[len(self.rows) - 1 - i] for i in reversed(indices)]
        return [self.rows[i] for i in indices]

    def set_round(self, number):
        self.number = number
        self.dialog.play_order = self.row_order(number)
        self.loops = [self.program.loops[i] for i in self.program.order(number)]
        self.ends = np.cumsum([loop.frames for loop in self.loops])

    def following_row(self):
        step = -1 if self.program.reverse else 1
        return self.row_order(self.number + step)[0]

    def seek(self, frame):
        """Seek within the displayed period without rebuilding the playlist or device."""
        if not self.player or not self.player.playing:
            return
        index = self.dialog.active_slot
        if self.player.options.reverse:
            index = len(self.loops) - 1 - index
        loop = self.loops[index]
        self.player.seek_frame(self.number * self.program.round_frames + int(self.ends[index]) - loop.end + frame)
        self.tick(0)

    def tick(self, _=None):
        # Keep the same candidate under the pointer for the duration of a drag.
        if self.player and self.player.playing and not self.dialog.wave.positioning:
            pos = min(self.player.frames - 1, max(0, self.player.current_frame))
            number, pos = divmod(pos, self.program.round_frames)
            if number != self.number:
                self.set_round(number)
                self.dialog.active_slot = -1
            index = int(np.searchsorted(self.ends, pos, side="right"))
            frame = self.loops[index].end - (int(self.ends[index]) - pos)
            if self.player.options.reverse:
                index = len(self.loops) - 1 - index
            if self.dialog.active_slot != index:
                self.dialog.audition_row(index)
            self.dialog.wave.set_pos(frame / self.dialog.take["frames"])
