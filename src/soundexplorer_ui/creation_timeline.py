"""Group selection, source waveforms and automation in the Create workspace."""
from functools import lru_cache
from pathlib import Path

import numpy as np
from PySide6.QtCore import QEasingCurve, QLineF, QPointF, QRect, QRectF, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen, QPixmap, QPolygonF, QRegion
from PySide6.QtWidgets import QApplication, QFrame, QScrollArea, QWidget

from soundexplorer_core.layers import mapped_sync, play_rates, source_key, timeline

from . import motion, signal_graphics, theme
from .i18n import tr
from .icons import renderer

# Distinct automation lanes on the same dark waveform surface as the source editor.
LANES = {"pitch": ("Pitch", "#ffb653"), "gain": ("Volume", "#a5dc83"),
         "pan": ("Pan", "#84c6ff"), "tone": ("Tone", "#df9ad9")}
STAGGER_MS = 300
SWEEP_MS = 280


@lru_cache(maxsize=256)
def _wave_times(rates, size):
    times = np.linspace(0., 1., size)
    if len(rates) == 1:
        return times
    return np.array([mapped_sync(rates, t) for t in times])


class Arrangement(QScrollArea):
    selected = Signal(int, int, object)
    play_group = Signal(int)
    lock_group = Signal(int)
    offset_changed = Signal(int, float)
    drag_selection = Signal()
    released = Signal()
    audition = Signal()

    def __init__(self):
        super().__init__()
        self.setFrameShape(QFrame.NoFrame)
        self.setWidgetResizable(True)
        self.setMinimumHeight(170)
        self.canvas = _Canvas(self)
        self.setWidget(self.canvas)
        # The canvas paints its own background. An opaque child would prevent
        # the workspace beneath it from being cleared during the page fade.
        self.canvas.setAutoFillBackground(False)
        self.setAccessibleName(tr("Multitrack timeline"))
        self.setFocusPolicy(Qt.StrongFocus)

    def display(self, scenes, peaks, original, selection, animate=False, locked=frozenset(), *, restore=False):
        c = self.canvas
        rows = max((len(scene["layers"]) for scene in scenes), default=0)
        old = c.scenes
        same_mode = original == c.original
        # Rolling or editing the same Original keeps every result fully visible.
        live = (same_mode and original and bool(old) and bool(scenes) and not restore
                and (not animate or old[0] is scenes[0]))
        transition = not live and (animate or restore or not same_mode or len(scenes) != len(old) or rows != c.rows)
        visible = c.isVisible() and not motion.reduced(c)
        stationary = set()
        outgoing = None
        if transition and visible and old:
            if same_mode:
                stationary = {i for i, (a, b) in enumerate(zip(old, scenes))
                              if (i in locked or theme.signal) and a["layers"] == b["layers"]}
            outgoing = self.viewport().grab()
        if not live or not visible or c.entering:
            c.finish_transition()
        c.move_row = c.move_offset = None
        c.scenes, c.peaks, c.original = scenes, peaks, original
        if not scenes:
            c.cards[original].clear()
        c.locked = locked
        c.press = c.hover = None
        c.setCursor(Qt.ArrowCursor)
        c.update_hint()
        c.plans = [timeline(scene) for scene in scenes]
        c.scales = dict.fromkeys(LANES, .1)
        for scene in scenes:
            for item in scene["layers"]:
                for key, values in item.get("curves", {}).items():
                    if key in LANES and len(values) > 1:
                        c.scales[key] = max(c.scales[key], max(map(abs, values)))
        c.length = max((plan.frames / scene["rate"] for scene, plan in zip(scenes, c.plans, strict=True)), default=1.)
        c.rows = rows
        c.setMinimumSize(len(scenes) * 188, c.header + c.rows * 78 + theme.INSET)
        if animate:
            self.horizontalScrollBar().setValue(0)
            self.verticalScrollBar().setValue(0)
        self.focus_group(selection)
        if transition and visible:
            if theme.signal and same_mode and len(old) == len(scenes) and animate and not restore:
                c.scanning = set(range(len(scenes))) - stationary
            c.reveal(outgoing, stationary)
        elif live and visible:
            c.scan_changes(old)

    def focus_group(self, selection):
        c = self.canvas
        c.selection = selection
        if c.scenes:
            rect = c.cell(selection.group, selection.layer)
            self.ensureVisible(rect.center().x(), rect.center().y(), rect.width() // 2, rect.height() // 2)
        c.update()

    def set_time(self, value):
        c = self.canvas
        previous, c.time = c.time, value
        if not c.scenes or previous == value:
            return
        if previous is None or value is None:
            c.update(c.card(c.selection.group))
        else:
            bounds = c.cell(c.selection.group, 0)
            scale = (bounds.width() - 14) / c.length
            old, new = round(previous * scale), round(value * scale)
            if old != new:
                for x in (old, new):
                    c.update(bounds.left() + 7 + x - 2, c.header, 5, c.height() - c.header)

    def wheelEvent(self, event):
        self.canvas.finish_transition()
        if event.modifiers() & Qt.ShiftModifier:
            pixels, angle = event.pixelDelta(), event.angleDelta()
            delta = pixels.y() or pixels.x() or (angle.y() or angle.x()) * self.canvas.column_width / 120
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - round(delta))
            event.accept()
            return
        super().wheelEvent(event)

    def keyPressEvent(self, event):
        c = self.canvas
        if event.key() == Qt.Key_Escape and c.move_row is not None:
            c.press = c.move_row = c.move_offset = None
            c.update()
            return
        if c.scenes and event.key() in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down):
            c.finish_transition()
            col = c.selection.group + int(event.key() == Qt.Key_Right) - int(event.key() == Qt.Key_Left)
            row = c.selection.layer + int(event.key() == Qt.Key_Down) - int(event.key() == Qt.Key_Up)
            col = max(0, min(len(c.scenes) - 1, col))
            last = len(c.scenes[col]["layers"]) - 1
            self.selected.emit(col, max(-1, min(last, row)), event.modifiers())
        else:
            super().keyPressEvent(event)


class _Canvas(QWidget):
    header = 40

    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.scenes = []
        self.original = False
        self.cards = {False: {}, True: {}}
        self.rows = 0
        self.changed = set()
        self.scanning = set()
        self.sweep = motion.Tween(self, done=self.changed.clear)
        self.lock_feedback = motion.Tween(self)
        self.lock_target = None
        self.time = None
        self.press = None
        self.deferred = False
        self.hover = None
        self.setMouseTracking(True)
        self.animation = QVariantAnimation(self)
        self.animation.valueChanged.connect(self._advance)
        self.animation.finished.connect(self.finish_transition)
        self.outgoing = None
        self.entering = False
        self.move_row = self.move_offset = None
        self.elapsed = 10000
        self.hint = tr("Select groups or layers · Ctrl / Shift to extend · Space to listen · Drag to DAW")
        self.setToolTip(self.hint)

    def _advance(self, value):
        self.elapsed = value
        self.update()

    def finish_transition(self):
        self.animation.stop()
        self.outgoing = None
        self.entering = False
        self.changed.clear()
        self.scanning.clear()
        self.sweep.stop()
        self._advance(10000)

    def reveal(self, outgoing=None, stationary=frozenset()):
        if (not self.scenes and outgoing is None) or motion.reduced(self):
            return
        self.outgoing = outgoing
        self.stationary = stationary
        if outgoing is not None:
            self.snapshot_clip = QRegion(self.rect())
            for col in stationary:
                self.snapshot_clip -= QRegion(self.card(col))
        self.entering = bool(self.scenes)
        self.first_visible = int(self.owner.horizontalScrollBar().value() / self.column_width)
        count = max(1, min(len(self.scenes), 1 + self.owner.viewport().width() // 188))
        self.delay = min(44, STAGGER_MS // max(1, count - 1))
        self.elapsed = 0
        self.animation.setDuration(motion.PANEL_MS + self.delay * (count - 1))
        self.animation.setStartValue(0)
        self.animation.setEndValue(self.animation.duration())
        self.animation.start()

    def scan_changes(self, previous):
        self.changed.clear()
        self.changed.update((col, row) for col, scene in enumerate(self.scenes) if col not in self.locked
                            for row, layer in enumerate(scene["layers"])
                            if col >= len(previous) or row >= len(previous[col]["layers"])
                            or previous[col]["layers"][row] != layer)
        # Keep moving down during a drag, even if new values arrive every frame.
        if self.changed and not self.sweep.running:
            self.sweep.to(1., SWEEP_MS, start=0., curve=QEasingCurve.Linear)

    def paint_sweep(self, p):
        view = self.owner.viewport().rect().translated(-self.pos())
        top = max(view.top(), self.header)
        y = top + (view.bottom() - top + 56) * self.sweep.level
        band = QRect(view.left(), round(y) - 54, view.width(), 56)
        gradient = QLinearGradient(0, y - 54, 0, y + 2)
        for t, opacity in ((0, 0), (.9, .09), (.96, .32), (1, 0)):
            gradient.setColorAt(t, motion.accent(opacity))
        for col, row in self.changed:
            area = self.cell(col, row).adjusted(3, 3, -3, -3).intersected(band)
            if not area.isEmpty():
                p.fillRect(area, gradient)

    @property
    def column_width(self):
        return min(420, self.width() / max(1, len(self.scenes)))

    def card(self, col):
        width = self.column_width
        x = round(col * width)
        return QRect(x + 3, 1, round((col + 1) * width) - x - 6, self.height() - 2)

    def cell(self, col, row):
        bounds = self.card(col)
        if row < 0:
            return QRect(bounds.x(), bounds.y(), bounds.width(), self.header - 1)
        height = (self.height() - self.header - theme.GAP) / self.rows
        top = self.header + round(row * height)
        return QRect(bounds.x() + theme.GAP, top, bounds.width() - 2 * theme.GAP,
                     self.header + round((row + 1) * height) - top - theme.GAP)

    def play_rect(self, col):
        return QRect(self.card(col).x() + 6, 5, 30, 30)

    def lock_rect(self, col):
        return QRect(self.card(col).right() - 35, 5, 30, 30)

    def hit(self, point):
        if not self.scenes or not self.rect().contains(point):
            return None
        col = int(point.x() / self.column_width)
        if col >= len(self.scenes) or not self.card(col).contains(point):
            return None
        if self.play_rect(col).contains(point):
            return col, -2
        if (not self.original or col) and self.lock_rect(col).contains(point):
            return col, -3
        for row in range(len(self.scenes[col]["layers"])):
            if self.cell(col, row).contains(point):
                return col, row
        return col, -1

    def waveform_row(self, point, hit):
        if self.original and hit and hit[0] == 0 and hit[1] >= 0:
            row = hit[1]
            if point.y() >= self.cell(0, row).top() + self.fontMetrics().height() + 9:
                return row
        return None

    def mousePressEvent(self, event):
        hit = self.hit(event.position().toPoint())
        if not hit or event.button() != Qt.LeftButton:
            return
        self.owner.setFocus()
        self.finish_transition()
        self.move_row = self.move_offset = None
        col, row = hit
        self.press = None
        if row == -3:
            self.owner.lock_group.emit(col)
            return
        if row == -2:
            self.owner.play_group.emit(col)
            return
        self.press = event.position().toPoint()
        # Keep a multi-selection intact until we know this is a click rather than a drag.
        s = self.selection
        selected = col in s.groups and (row == -1 if s.rows is None else row in s.rows)
        if not event.modifiers():
            self.move_row = self.waveform_row(self.press, hit)
        self.deferred = self.move_row is None and selected and len(s.indices) > 1 and not event.modifiers()
        if not self.deferred:
            self.owner.selected.emit(col, row, event.modifiers())
            if selected and event.modifiers() == Qt.ControlModifier and len(s.indices) > 1:
                self.press = None

    def mouseMoveEvent(self, event):
        point = event.position().toPoint()
        if self.press is not None and event.buttons() & Qt.LeftButton:
            if self.move_row is not None:
                delta = point.x() - self.press.x()
                if self.move_offset is not None or abs(delta) >= 2:
                    width = self.cell(0, self.move_row).width() - 14
                    initial = self.scenes[0]["layers"][self.move_row]["offset"]
                    ms = initial + delta * self.length * 1000 / width
                    self.move_offset = max(-10000., min(10000., round(ms, 2)))
                    self.setCursor(Qt.SizeHorCursor)
                    self.update(self.card(0))
            elif (point - self.press).manhattanLength() >= QApplication.startDragDistance():
                self.press = None
                self.owner.drag_selection.emit()
            return
        hit = self.hit(point)
        move_row = self.waveform_row(point, hit)
        button = hit if hit and (hit[1] < -1 or move_row is not None) else None
        if button != self.hover:
            self.hover = button
            self.setCursor(Qt.SizeHorCursor if move_row is not None else Qt.PointingHandCursor if button else Qt.ArrowCursor)
            self.update_hint()
            self.update()

    def update_hint(self):
        if self.hover and self.hover[1] >= 0:
            self.setToolTip(tr("Drag the waveform to move this layer. Drag its name to the DAW."))
        elif self.hover and self.hover[1] == -3:
            self.setToolTip(tr("Unlock group") if self.hover[0] in self.locked else tr("Lock group"))
        else:
            self.setToolTip(self.hint)

    def leaveEvent(self, event):
        self.hover = None
        self.setCursor(Qt.ArrowCursor)
        self.update_hint()
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        self.owner.released.emit()
        row, offset = self.move_row, self.move_offset
        self.move_row = self.move_offset = None
        if row is not None and offset is not None:
            self.press = None
            self.owner.offset_changed.emit(row, offset)
            self.update()
            return
        if self.press is not None and self.deferred and (hit := self.hit(self.press)):
            self.owner.selected.emit(*hit, Qt.NoModifier)
        self.press = None

    def mouseDoubleClickEvent(self, event):
        hit = self.hit(event.position().toPoint())
        if hit and hit[1] >= -1 and event.button() == Qt.LeftButton:
            self.owner.selected.emit(*hit, Qt.NoModifier)
            self.owner.audition.emit()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.fillRect(self.rect(), QColor(theme.colors.background))
            if not self.scenes:
                hint = (tr("Right-click a group in Create or select 2 to 8 sounds in List to make variations.")
                        if self.original else tr("Enter keywords and choose a library."))
                box = self.rect().adjusted(16, 0, -16, 0)
                flags = Qt.AlignCenter | Qt.TextWordWrap
                if theme.signal and p.boundingRect(box, flags, hint).height() <= 48:
                    signal_graphics.standby(p, self.rect())
                p.setPen(QColor(theme.colors.muted))
                p.drawText(box, flags, hint)
            p.setFont(theme.numeric_font(self))
            p.setRenderHint(QPainter.Antialiasing)
            view = self.owner.viewport().rect().translated(-self.pos())
            cache = self.cards[self.original]
            for col in tuple(cache):
                if col >= len(self.scenes) or not view.intersects(self.card(col)):
                    del cache[col]
            for i, scene in enumerate(self.scenes):
                card = self.card(i)
                if not event.rect().intersects(card):
                    continue
                p.save()
                progress = 1.
                if self.entering and i not in self.stationary:
                    delay = min(STAGGER_MS, max(0, i - self.first_visible) * self.delay)
                    progress = max(0., min(1., (self.elapsed - delay) / motion.PANEL_MS))
                    p.setOpacity(1 - (1 - progress) ** 3)
                    p.translate(0, 9 * (1 - progress) ** 3)
                if progress:
                    dynamic = ((self.time is not None and i == self.selection.group)
                               or (self.move_offset is not None and not i)
                               or (self.lock_target == i and self.lock_feedback.running))
                    if dynamic or not view.intersects(card):
                        self.paint_card(p, i, scene, card, event.rect())
                    else:
                        p.drawPixmap(card.topLeft(), self.card_image(i, scene, card))
                    if i in self.scanning:
                        signal_graphics.scan(p, card.adjusted(3, self.header, -3, -3), progress)
                p.restore()
            if self.changed:
                self.paint_sweep(p)
            if self.outgoing is not None and self.elapsed < motion.PANEL_MS:
                p.setClipRegion(self.snapshot_clip)
                p.setOpacity((1 - self.elapsed / motion.PANEL_MS) ** 2)
                p.drawPixmap(-self.pos(), self.outgoing)

    def card_image(self, col, scene, card):
        # Scenes are immutable snapshots. Retain only the visible columns of each mode.
        cache = self.cards[self.original]
        dpr = self.devicePixelRatioF()
        selected = self.selection.rows if col in self.selection.groups else frozenset()
        hover = self.hover[1] if self.hover and self.hover[0] == col else None
        key = (card.size(), dpr, self.rows, self.length, self.scales, selected, hover, col in self.locked,
               self.font(), theme.colors, theme.highlight)
        saved = cache.get(col)
        if saved and saved[0] is scene and saved[1] is self.peaks and saved[2] == key:
            return saved[3]
        image = QPixmap(card.size() * dpr)
        image.setDevicePixelRatio(dpr)
        image.fill(Qt.transparent)
        with QPainter(image) as painter:
            painter.setFont(theme.numeric_font(self))
            painter.setRenderHint(QPainter.Antialiasing)
            painter.translate(-card.topLeft())
            self.paint_card(painter, col, scene, card, card)
        cache[col] = scene, self.peaks, key, image
        return image

    def paint_card(self, p, i, scene, card, dirty):
        plan = self.plans[i]
        length = self.length
        if not i and self.move_offset is not None:
            layers = list(scene["layers"])
            layers[self.move_row] = dict(layers[self.move_row], offset=self.move_offset)
            scene = dict(scene, layers=layers, alignment=None)
            plan = timeline(scene)
            length = max(length, plan.frames / scene["rate"])
        head = self.cell(i, -1)
        active = i in self.selection.groups and self.selection.rows is None
        playing = i == self.selection.group and self.time is not None
        p.setBrush(QColor(theme.selection if active else theme.colors.surface))
        p.setPen(QPen(QColor(theme.highlight if active else theme.colors.line), 1.6 if active else 1))
        p.drawRoundedRect(QRectF(card).adjusted(1, 1, -1, -1), theme.RADIUS, theme.RADIUS)
        play = self.play_rect(i)
        hot = self.hover == (i, -2) or playing
        hot_color = theme.SIGNAL_CURSOR if theme.signal and playing else theme.highlight
        p.setBrush(QColor(hot_color if hot else theme.colors.field))
        p.setPen(Qt.NoPen)
        if theme.signal:
            p.drawRect(play.adjusted(2, 2, -2, -2))
        else:
            p.drawEllipse(play.adjusted(2, 2, -2, -2))
        renderer("stop" if playing and active else "play", theme.colors.background if hot else theme.colors.ink).render(
            p, QRectF(play.adjusted(8, 8, -8, -8)))
        p.setPen(QColor(theme.highlight if active else theme.colors.ink))
        title = tr("Original") if self.original and not i else tr("Group {0:02}", i + int(not self.original))
        if not self.original or i:
            locked = i in self.locked
            if self.lock_target == i and self.lock_feedback.level:
                p.setBrush(motion.accent(.27 * self.lock_feedback.level))
                p.drawEllipse(self.lock_rect(i).adjusted(2, 2, -2, -2))
            color = theme.highlight if locked or self.hover == (i, -3) else theme.colors.muted
            renderer("lock" if locked else "unlock", color).render(p, QRectF(self.lock_rect(i).adjusted(7, 7, -7, -7)))
            head = head.adjusted(0, 0, -30, 0)
        label = head.adjusted(39, 0, -6, 0)
        if theme.signal:
            serial = "ORG" if self.original and not i else f"{i + int(not self.original):02}"
            width = signal_graphics.number_chip(p, label, serial, active=i in self.selection.groups)
        else:
            width = p.fontMetrics().horizontalAdvance(title)
            p.drawText(label, Qt.AlignVCenter | Qt.AlignLeft, p.fontMetrics().elidedText(title, Qt.ElideRight, label.width()))
        p.setPen(QColor(theme.colors.muted))
        duration = f"{plan.frames / scene['rate']:.2f} s"
        if width + p.fontMetrics().horizontalAdvance(duration) + 8 <= label.width():
            p.drawText(label, Qt.AlignVCenter | Qt.AlignRight, duration)
        bounds = self.cell(i, 0)
        scale = (bounds.width() - 14) / (length * scene["rate"])
        cursor = bounds.left() + 7 + round(self.time * scene["rate"] * scale) if playing else None
        for j, (item, slot) in enumerate(zip(scene["layers"], plan.placements, strict=True)):
            rect = self.cell(i, j)
            if dirty.intersects(rect):
                selected = i == self.selection.group and self.selection.rows is not None and j in self.selection.rows
                self.paint_layer(p, rect, item, slot, scale, selected, self.original and not i, cursor)
        if cursor is not None and not theme.signal:
            p.setPen(QPen(QColor(theme.GRAPHITE_CURSOR), 1))
            p.drawLine(cursor, self.header, cursor, self.height() - theme.GAP)

    def paint_layer(self, p, rect, item, slot, scale, selected, original, cursor):
        p.save()
        # Layers use the dark waveform surface even when the surrounding panels are light.
        accent = QColor(*theme.ACCENT_RGB)
        p.setBrush(QColor(theme.blend(theme.RULER, accent, .14) if selected else theme.RULER))
        p.setPen(QPen(accent if selected else QColor(theme.WAVE_GRID), 1.5 if selected else 1))
        radius = 0 if theme.signal else max(4, theme.RADIUS - 2)
        p.drawRoundedRect(QRectF(rect).adjusted(1, 1, -1, -1), radius, radius)
        p.setClipRect(rect.adjusted(3, 3, -3, -3))
        p.setRenderHint(QPainter.Antialiasing, False)
        p.setPen(QColor(theme.WAVE_TEXT))
        label = item.get("label") or Path(item["path"]).stem
        title = rect.adjusted(8, 5, -8, 0)
        if original:
            value = round(item["offset"], 2)
            offset = (f"{value:+.2f}".rstrip("0").rstrip(".") if value else "0") + " ms"
            p.setPen(accent if selected else QColor(theme.WAVE_TEXT))
            p.drawText(title, Qt.AlignTop | Qt.AlignRight, offset)
            title.adjust(0, 0, -p.fontMetrics().horizontalAdvance(offset) - 8, 0)
            p.setPen(QColor(theme.WAVE_TEXT))
        if theme.signal:
            p.setFont(self.font())
        p.drawText(title, Qt.AlignTop | Qt.AlignLeft, p.fontMetrics().elidedText(label, Qt.ElideMiddle, title.width()))
        plot = QRect(rect.x() + 7 + round(slot.start * scale), rect.y() + p.fontMetrics().height() + 9,
                     max(2, round(slot.frames * scale)), rect.height() - p.fontMetrics().height() - 18)
        shade = QColor(theme.colors.ink) if theme.signal and not selected else QColor(accent)
        shade.setAlpha(26 if selected else 13)
        p.fillRect(plot, shade)
        center = plot.center().y()
        p.setPen(QColor(theme.WAVE_GRID))
        p.drawLine(plot.left(), center, plot.right(), center)
        peaks = self.peaks.get(source_key(item))
        if peaks is not None:
            if item["reverse"]:
                peaks = peaks[::-1]
            x = plot.left() + (plot.width() - 1) * _wave_times(play_rates(item), len(peaks))
            y = center - peaks * (.43 * plot.height())
            ink = QColor(accent if selected else theme.WAVE_TEXT)
            ink.setAlpha(170)
            p.setPen(QPen(ink, max(1., plot.width() / len(peaks))))
            p.drawLines([QLineF(px, low, px, high - 1) for px, (low, high) in zip(x, y, strict=True)])
        p.setRenderHint(QPainter.Antialiasing)
        for key, values in item.get("curves", {}).items():
            if key not in LANES or len(values) < 2:
                continue
            color = QColor(LANES[key][1])
            color.setAlpha(125 if theme.colors != theme.PALETTES["contrast"] else 205)
            amplitude = .38 * plot.height() / self.scales[key]
            points = [QPointF(plot.left() + i * (plot.width() - 1) / (len(values) - 1), center - value * amplitude)
                      for i, value in enumerate(values)]
            p.setPen(QPen(color, 1.3))
            p.drawPolyline(QPolygonF(points))
        if theme.signal and cursor is not None:
            # Align every layer at the same time without crossing its filename or offset.
            p.setRenderHint(QPainter.Antialiasing, False)
            p.fillRect(cursor - 1, plot.y(), 3, plot.height(), QColor(theme.SIGNAL_INK))
            p.fillRect(cursor, plot.y(), 1, plot.height(), QColor(theme.SIGNAL_CURSOR))
        p.restore()
