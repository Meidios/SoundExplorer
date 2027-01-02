"""Spatial result browser sharing the file table's selection and preview pipeline."""

import time
from pathlib import Path

import numpy as np
from PySide6.QtCore import QEasingCurve, QEvent, QPointF, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QVBoxLayout, QWidget

from soundexplorer_core.storage import normalize_path
from soundexplorer_services.space import TIMBRES, SpaceController

from . import icons, motion, signal_graphics, theme
from .i18n import tr
from .results import TableSelection

TIMBRE_COLORS = ("#ff627b", "#ff994c", "#ffd25c", "#a2e26a", "#47d7d1", "#609cff", "#bc8aff")
UCS_COLORS = ("#ff815f", "#56cdff", "#ffce59", "#b897ff", "#56dfad", "#ff779e", "#abb8ca")
# Match the preview's dark monitoring surface, including in the light workspace.
BG = "#191a1c"
MUTED = "#acaeb2"
INK = "#f2f3f4"


def background():
    return theme.CANVAS if theme.signal else BG


def font(size, weight=500):
    face = QFont()
    face.setPixelSize(size)
    face.setWeight(QFont.Weight(weight))
    return face


def dot(p, point, color, radius):
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(color))
    p.drawEllipse(point, radius, radius)


def box(p, rect, color, radius=6, line=None):
    p.setPen(QPen(QColor(line), 1) if line else Qt.NoPen)
    p.setBrush(QColor(color))
    if theme.signal:
        p.drawRect(rect)
    else:
        p.drawRoundedRect(rect, radius, radius)


def label(p, rect, text, color=INK, size=12, weight=500, align=Qt.AlignCenter):
    p.setFont(font(size, weight))
    if theme.signal:
        color = theme.colors.muted if color in (MUTED, "#c0c2c6") else theme.colors.ink
    p.setPen(QColor(color))
    p.drawText(rect, align, p.fontMetrics().elidedText(text, Qt.ElideRight, max(0, int(rect.width()))))


def symbol(p, name, x, y, color=INK, size=16):
    icons.renderer(name, color).render(p, QRectF(x - size / 2, y - size / 2, size, size))


class SpaceView(QWidget):
    def __init__(self, window, parent):
        super().__init__(parent)
        self.hide()
        self.w = window
        self.model = window.tbl.model()
        self.controller = SpaceController(self)
        self.controller.ready.connect(self.accept_map)
        self.controller.progress.connect(self.map_progress)
        self.preparing = None
        self.controller.ranked.connect(self.accept_neighbors)
        self.controller.failed.connect(self.failed)
        self.controller.compare_failed.connect(self.compare_failed)
        self.index = self.layer = self._backdrop = None
        self.message = ""
        self.area = QRectF()
        self.center = np.zeros(2)
        self.using_ucs = False
        self.segment_mode = False
        self.solo = None
        self.zoom = 1.0
        self.offset = np.zeros(2)
        self.drag = None
        self.last_pick = 0
        self.current = self.reference = self.hover = None
        self.neighbors = []
        self.strip_offset = 0
        self._wheel_delta = 0.
        self.controls = []
        self.ring = motion.Tween(self)
        self.zoom_motion = motion.Tween(self, self._zoom_frame)
        self.prior_layer = self.prior_strip = None
        self.colors_motion = motion.Tween(self, done=self._release_layer)
        self.strip_motion = motion.Tween(self, done=self._release_strip)
        self.setMinimumHeight(154)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName(tr("Space · sound map"))
        self.setAccessibleDescription(
            tr("Click a sound, drag across points to audition, drag empty space to pan, wheel to zoom. Up and down compare similar sounds.")
        )
        self.setToolTipDuration(1800)

        self.refresh_timer = QTimer(self, singleShot=True)
        self.refresh_timer.timeout.connect(self.refresh)
        self.rank_timer = QTimer(self, singleShot=True, interval=80)
        self.rank_timer.timeout.connect(self.rank)
        self.sweep_timer = QTimer(self, singleShot=True, timerType=Qt.PreciseTimer)
        self.sweep_timer.timeout.connect(self.sweep)
        self.pending = None
        self.pending_segment = None
        self.deferred_map = None
        self.rebuild_timer = QTimer(self, singleShot=True, interval=1200)
        self.rebuild_timer.timeout.connect(self.refresh_analysis)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)

    def bind(self):
        self.w.bSpace.toggled.connect(self.toggle)
        self.model.modelReset.connect(self.schedule_refresh)
        self.model.layoutChanged.connect(self.schedule_refresh)
        self.model.rowsRemoved.connect(self.schedule_refresh)
        self.w.tbl.itemSelectionChanged.connect(self.sync_selection)
        self.w._preview.ready.connect(self.preview_changed)
        self.w._search.thumbnails.connect(self.thumbnails_ready)

    def shutdown(self, shutdown):
        self.clear()
        self.rebuild_timer.stop()
        self.controller.close(shutdown)

    def restore(self, enabled, ucs, segments=False):
        self.using_ucs = ucs
        self.segment_mode = segments
        (self.w.bSpace if enabled else self.w.bList).setChecked(True)
        if enabled and self.index is not None:
            self.solo = None
            self.recolor()
            self.reset_reference()

    def toggle(self, enabled):
        self.w.tbl.setVisible(not enabled)
        self.setVisible(enabled)
        notice = self.w.searchNotice
        shown = not notice.isHidden()
        target = self if enabled else self.w.tbl.viewport()
        notice.parentWidget().layout().removeWidget(notice)
        target.layout().addWidget(notice, 0, Qt.AlignCenter)
        notice.setVisible(shown)
        if enabled:
            self.schedule_refresh()
        else:
            self.clear()
            if self.rebuild_timer.isActive() or not self.controller.cached:
                self.rebuild_timer.stop()
                self.controller.invalidate()
            self.w.tbl.scrollTo(self.w.tbl.currentIndex())
            self.w.tbl._schedule_fit()
        self.w._focus_results()
        if not self.w.bCreate.isChecked():
            motion.reveal_page(self if enabled else self.w.tbl)

    def clear(self, *, retain_map=False):
        self._cancel_transitions()
        self.preparing = None
        self.setToolTip("")
        self.controller.filter.set()
        self.controller.rank.set()
        self.sweep_timer.stop()
        self.rank_timer.stop()
        self.refresh_timer.stop()
        self.deferred_map = None
        self.pending = self.drag = self.current = self.hover = self.reference = None
        self.pending_segment = None
        # A model reset invalidates every row index immediately. Only the rendered
        # dots survive, never a hit target, neighbor, or deferred selection.
        if not retain_map:
            self._backdrop = None
        elif self.layer is not None:
            self._backdrop = self.layer
        self.index = self.layer = None
        self.xy = self.positions = self.targets = self.screen_x = self.screen_y = None
        self.active = self.matches = self.codes = None
        self.neighbors = []
        self.strip_offset = 0
        self._wheel_delta = 0.
        self.controls = []
        self.update()

    def changed(self, *, finished=False):
        if self.isHidden():
            self.controller.invalidate()
        elif finished:
            self.rebuild_timer.start(1200)
        elif not self.w._closing and not self.rebuild_timer.isActive():
            # Bound the update rate even during a sustained stream of analysis batches.
            self.rebuild_timer.start(10000 if self.index is not None else 1200)

    def refresh_analysis(self):
        if self.w._closing or self.isHidden():
            return
        if self.drag is not None or (self.controller.scope and not self.controller.cached):
            self.rebuild_timer.start(1200)
            return
        # Batch updates only append rows or update them in place. The old
        # positions remain usable until the replacement map is ready.
        self.controller.invalidate()
        self.refresh()

    def rebuild(self):
        self.rebuild_timer.stop()
        self.controller.invalidate()
        self.schedule_refresh()

    def schedule_refresh(self):
        if self.isHidden() or self.w._closing:
            return
        scope = self.controller.scope
        same_files = (
            scope is not None and scope[0] == self.w._databases() and scope[1] is None
            and not scope[3] and not self.segment_mode and self.w._active_tab.candidates is None
        )
        self.clear(retain_map=same_files)
        self.message = tr("Preparing sound map…")
        self.preparing = (self.message, 0, 0)
        self.refresh_timer.start(0)

    def refresh(self):
        if self.w._closing or self.isHidden():
            return
        # The empty reset and a partial first page are intermediate list states.
        # Wait for the final match set before recoloring the previous file map.
        if self._backdrop is not None and self.w._results.awaiting_results:
            return
        tab = self.w._active_tab
        restricted = None
        if tab and tab.candidates is not None:
            restricted = {}
            for row in self.model.rows:
                path = row["path"]
                database = self.model.source_for_row(row)
                if database:
                    restricted.setdefault(database, []).append(path)
            databases = tuple(restricted)
        else:
            databases = self.w._databases()
        candidates = tuple(tuple(paths) for paths in restricted.values()) if restricted is not None else None
        segment_scope = None
        if self.segment_mode:
            rows = self.model.rows
            segment_scope = (
                tuple(
                    (
                        row.get("segment_id") or normalize_path(row["path"]),
                        row.get("start_frame"),
                        row.get("end_frame"),
                    )
                    for row in rows
                ),
            )
        scope = (databases, candidates, self.w.db.conn.total_changes, self.segment_mode, segment_scope)
        if scope != self.controller.scope:
            if self.index is None:
                self.zoom = 1.0
                self.offset = np.zeros(2)
                self.solo = None
            self.controller.invalidate()
        if self.model.rows or self.controller.scope == scope:
            self.controller.request(
                scope, self.model.path_positions(), restricted,
                segment_rows=list(self.model.rows) if self.segment_mode else None,
                segment_mode=self.segment_mode,
                segment_cache=self.w._wave_store.take_cache,
            )
        elif not self.w._results.awaiting_results:
            self._backdrop = None
            self.message = ""
            self.preparing = None
            self.update()

    def map_progress(self, build, stage, done, total):
        if (self.isHidden() or build is not self.controller.build or build.is_set()
                or self.controller.filter.is_set() or self.w._closing):
            return
        key, _, scope = stage.partition(" ")
        title = {
            "read": tr("Reading sound features"),
            "takes": tr("Finding takes in files"),
            "features": tr("Comparing timbres"),
            "layout": tr("Arranging sound map"),
            "project": tr("Placing sounds"),
            "match": tr("Matching search results"),
        }[key]
        self.setToolTip("")
        self.preparing = ((title + " " + scope).strip(), done, total)
        self.update()

    def accept_map(self, token, index, positions):
        if token.is_set():
            return
        self.preparing = None
        if self.drag is not None:
            self.deferred_map = (token, index, positions)
            return
        if index is None:
            self.clear()
            self.solo = None
            self.message = tr("No analyzed sounds yet · Open List to browse all files")
            self.update()
            return
        if self.index is not None and self.using_ucs and self.solo is not None:
            name = self.index.ucs_names[self.solo]
            self.solo = index.ucs_names.index(name) if name in index.ucs_names else None
        self._cancel_transitions()
        self.deferred_map = None
        self.controls = []
        self._backdrop = None
        self.index = index
        self.positions = positions
        self.matches = positions >= 0
        self.recolor()
        self.sync_selection()

    def failed(self, token, message):
        if not token.is_set():
            self.controller.invalidate()
            self._backdrop = None
            self.preparing = None
            self.message = tr("Cannot build sound map. ") + message
            if self.index is not None:
                self.w.statusBar().showMessage(self.message, 6000)
            self.update()

    def _release_layer(self):
        self.prior_layer = None

    def _release_strip(self):
        self.prior_strip = None

    def _cancel_transitions(self):
        self.zoom_motion.stop()
        self.ring.snap()
        self.colors_motion.stop()
        self.strip_motion.stop()
        self._release_layer()
        self._release_strip()

    def recolor(self, *, animate=False):
        if self.index is None:
            return
        self.zoom_motion.stop()
        self.colors_motion.stop()
        if animate and self.layer is not None and self.isVisible() and not motion.reduced(self):
            if self.prior_layer is None:
                self.prior_layer = self.layer
            else:
                # A second click starts from the visible blend.
                with QPainter(self.prior_layer) as p:
                    p.setOpacity(1 - self.colors_motion.level)
                    p.drawImage(0, 0, self.layer)
        else:
            self._release_layer()
        if self.using_ucs:
            self.groups = list(zip(self.index.ucs_names, UCS_COLORS))
            self.codes = self.index.ucs
        else:
            self.groups = list(zip(TIMBRES, TIMBRE_COLORS))
            self.codes = self.index.timbre
        self.counts = np.bincount(self.codes[self.matches], minlength=len(self.groups))
        self.active = self.matches
        if self.solo is not None:
            self.active = self.matches & (self.codes == self.solo)
        self.count = int(self.active.sum())
        self.hover = self.layer = None
        if self.prior_layer is not None:
            self.colors_motion.to(0, motion.MAP_MS, start=1.)
        self.update()

    def preview_changed(self, generation, preview):
        if (
            self.pending_segment
            and generation == self.w._preview.generation
            and normalize_path(preview.path) == normalize_path(self.pending_segment[0])
            and not self.w._preview.pending
            and self.w._loaded_fp == preview.path
        ):
            self.w.wav.select_frames(self.pending_segment[1], self.pending_segment[2])
            self.pending_segment = None
        if self.index is not None and generation == self.w._preview.generation:
            if self.segment_mode:
                current_key = None
                if self.current is not None and self.index.records:
                    current_key = self.index.records[int(self.current)].get("segment_id")
                selected_keys = self.w.tbl.get_selected_keys()
                selected_key = selected_keys[0] if len(selected_keys) == 1 else None
                needs_sync = current_key != selected_key
            else:
                needs_sync = self.index.keys.get(normalize_path(preview.path)) != self.current
            if needs_sync:
                self.sync_selection()

    def thumbnails_ready(self, generation, images):
        if self.neighbors and generation == self.w._search.generation:
            self.update()

    def sync_selection(self):
        if self.index is None:
            return
        if self.w.tbl.selection_count() != 1:
            selected = None
        elif self.segment_mode:
            key = self.w.tbl.get_selected_keys()[0]
            selected = next(
                (
                    i for i, record in enumerate(self.index.records or ())
                    if record.get("segment_id") == key
                ),
                None,
            )
        else:
            selected = self.index.keys.get(normalize_path(self.w.tbl.get_selected_paths()[0]))
        self.current = selected if selected is not None and self.matches[selected] else None
        self.reset_reference()

    def reset_reference(self, *, feedback=False):
        self.controller.rank.set()
        self.rank_timer.stop()
        old_strip = self._capture_strip() if feedback and self.neighbors else None
        self.strip_motion.stop()
        self.prior_strip = old_strip
        if old_strip is not None:
            self.strip_motion.to(0, motion.CONFIRM_MS, start=1., curve=QEasingCurve.InQuad)
        self.reference = self.current
        self.neighbors = []
        self.strip_offset = 0
        self._wheel_delta = 0.
        self.controls = [control for control in self.controls if control[1] != "compare"]
        if self.current is not None:
            self.rank_timer.start()
        self.update()

    def rank(self):
        if self.reference is not None and self.index is not None:
            self.controller.compare(
                self.index, self.reference, self.active, self.w._settings.get("similarity_weights", {})
            )

    def _capture_strip(self):
        footer = self._footer_height()
        if footer >= 44 and self.isVisible() and self.drag is None and not motion.reduced(self):
            return self.grab(QRect(0, self.height() - footer, self.width(), footer))
        return None

    def accept_neighbors(self, token, neighbors):
        if not token.is_set():
            if neighbors and (strip := self._capture_strip()) is not None:
                self.prior_strip = strip
                self.strip_motion.to(0, motion.CONFIRM_MS, start=1.)
            self.neighbors = neighbors
            self.update()

    def compare_failed(self, token, message):
        if not token.is_set():
            self.reference = None
            self.w.statusBar().showMessage(tr("Similarity unavailable. ") + message, 6000)
            self.update()

    def row(self, i):
        if self.index.records is not None:
            return self.index.records[int(i)]
        return self.model.rows[int(self.positions[i])]

    def choose(self, i, *, compare=False, feedback=False):
        if self.index is None or i is None or not self.matches[i]:
            return
        row = self.row(i)
        path = row["path"]
        key = row.get("segment_id") or normalize_path(path)
        self.w.tbl.restore_selection(TableSelection((path,), path, 0, (key,), key))
        self.w._results.pending_selection = None
        self.current = i
        if self.segment_mode:
            self.pending_segment = (path, row["start_frame"], row["end_frame"])
        self.last_pick = time.monotonic()
        self.w._audition.request(self.w._settings["auto_play"], 140, sweep=True)
        if not compare:
            self.reset_reference(feedback=feedback)
        else:
            self._follow_comparison()
        if feedback:
            self.ring.to(0, motion.CONFIRM_MS, start=1.)
        else:
            self.ring.snap()
        self.update()

    def resizeEvent(self, event):
        self._cancel_transitions()
        self.layer = None
        self.controls = []
        self._follow_comparison()
        super().resizeEvent(event)

    def draw_map(self):
        scale = self.devicePixelRatioF()
        self.layer = QImage(self.size() * scale, QImage.Format_ARGB32_Premultiplied)
        self.layer.setDevicePixelRatio(scale)
        # Opaque rasters let an unchanged point keep its brightness throughout a crossfade.
        self.layer.fill(QColor(background()))
        area = self.area
        margin = min(31, area.height() * 0.09)
        self.center = np.array([area.center().x(), area.center().y()])
        size = np.array([area.width() - 100, area.height() - 2 * margin])
        self.xy = np.empty_like(self.index.coords, order="F")
        for axis in (0, 1):
            self.xy[:, axis] = (
                (self.index.coords[:, axis] - 0.5) * (size[axis] * self.zoom) + self.offset[axis] + self.center[axis]
            )
        x, y = self.xy.T
        visible = np.flatnonzero((x >= 0) & (x < self.width()) & (y >= area.top()) & (y < area.bottom()))
        # One real file per screen cell at overview scale. Filter hits take
        # precedence over context dots. Zoom resolves the underlying takes.
        if len(visible) > 6000:
            cell = max(5.0, (area.width() * area.height() / 18500) ** 0.5)
            stride = int(self.width() / cell) + 1
            slots = np.full(stride * (int(self.height() / cell) + 1), -1, dtype=np.int32)
            bins = (x[visible] / cell).astype(int) + (y[visible] / cell).astype(int) * stride
            slots[bins] = visible
            hits = self.active[visible]
            slots[bins[hits]] = visible[hits]
            visible = slots[slots >= 0]
        self.targets = visible[self.active[visible]]
        self.screen_x, self.screen_y = self.xy[self.targets].T
        radius = max(1.32, min(2.15, (area.width() * area.height() / 650000) ** 0.5 * 1.97))
        radius *= min(1.85, self.zoom**0.42, max(0.7, (3200 / max(1, len(visible))) ** 0.45))
        codes = np.where(self.active[visible], self.codes[visible].astype(int), -1)
        if len(visible) > 1800:
            self.rasterize(visible, codes, radius * scale)
            return
        p = QPainter(self.layer)
        p.setRenderHint(QPainter.Antialiasing)
        p.setClipRect(area)
        for code in range(-1, len(self.groups)):
            ids = visible[codes == code]
            if not len(ids):
                continue
            points = QPolygonF([QPointF(px, py) for px, py in self.xy[ids]])
            color = QColor(self.groups[code][1] if code >= 0 else "#3b3d40")
            color.setAlpha(238 if code >= 0 else 144)
            p.setPen(QPen(color, radius * (2 if code >= 0 else 1.4), Qt.SolidLine, Qt.RoundCap))
            p.drawPoints(points)
        p.end()

    def rasterize(self, visible, codes, radius):
        # Batch a small circular footprint across all visible points. The image
        # owns its memory and is reused across hover and selection changes.
        image = self.layer
        pixels = np.frombuffer(image.bits(), dtype=np.uint32).reshape(image.height(), image.width())
        xy = (self.xy[visible] * image.devicePixelRatio()).astype(np.int32)
        x, y = xy.T
        margin = int(np.ceil(radius))
        x = x.clip(margin, image.width() - margin - 1)
        y = y.clip(margin, image.height() - margin - 1)
        palette = [color for _, color in self.groups] + ["#303134"]
        for dy in range(-margin, margin + 1):
            for dx in range(-margin, margin + 1):
                coverage = min(1.0, radius + 0.5 - (dx * dx + dy * dy) ** 0.5)
                if coverage <= 0:
                    continue
                inks = np.array([QColor(theme.blend(background(), color, coverage)).rgb() for color in palette], dtype=np.uint32)
                pixels[y + dy, x + dx] = inks[codes]

    def color(self, i):
        return self.groups[self.codes[i]][1]

    def paintEvent(self, event):
        with QPainter(self) as painter:
            self.paint(painter)
            if self.preparing and self.w.searchNotice.isHidden():
                self.draw_progress(painter)

    def draw_progress(self, p):
        title, done, total = self.preparing
        width = min(374, self.width() - 24)
        if width < 120:
            return
        y = 44 if self.index is not None or self._backdrop is not None else (self.height() - 82) / 2
        rect = QRectF((self.width() - width) / 2, y, width, 82)
        box(p, rect, theme.colors.surface if theme.signal else "#26282b", 10, theme.colors.control)
        line = rect.adjusted(16, 10, -16, -49)
        label(p, line, title, INK, 14, 600, Qt.AlignLeft | Qt.AlignVCenter)
        detail = f"{done:,} / {total:,}   ·   {done * 100 // total}%" if total else (
            tr("{0:,} sounds", done) if done else tr("Reading library…"))
        label(p, line.translated(0, 22), detail, MUTED, 12, 500, Qt.AlignLeft | Qt.AlignVCenter)
        track = rect.adjusted(16, 61, -16, -16)
        box(p, track, theme.colors.field if theme.signal else "#42454a", 2)
        if total and done:
            track.setWidth(track.width() * min(1, done / total))
            box(p, track, theme.highlight, 2)

    def _footer_height(self):
        return 62 if self.height() > 240 else 44 if self.height() >= 200 else 36

    def paint(self, p):
        p.setRenderHint(QPainter.Antialiasing)
        width, height = self.width(), self.height()
        footer = self._footer_height()
        self.area = QRectF(0, 40, width, height - 40 - footer)
        self.controls = []
        box(p, QRectF(self.rect()), background(), 9)
        if self.index is None:
            if self._backdrop is not None:
                p.save()
                p.setClipRect(self.area)
                p.drawImage(0, 0, self._backdrop)
                p.restore()
                self.legend(p)
                self.navigation(p)
                self.strip(p, height - footer)
                self.controls = []
                return
            if self.w.searchNotice.isHidden():
                if theme.signal:
                    signal_graphics.standby(p, self.rect())
                if not self.preparing:
                    label(p, QRectF(self.rect()).adjusted(10, 0, -10, 0), self.message, MUTED, 13)
            return
        if self.layer is None or self.layer.devicePixelRatio() != self.devicePixelRatioF():
            self.draw_map()
        p.save()
        p.setClipRect(self.area)
        if self.prior_layer is not None:
            # Crossfade two cached rasters, never project the catalogue again per colour frame.
            p.drawImage(0, 0, self.prior_layer)
            p.setOpacity(1 - self.colors_motion.level)
        p.drawImage(0, 0, self.layer)
        p.setOpacity(1.)
        focus = self.hover if self.hover is not None else self.current
        if self.current is not None:
            target = QPointF(*self.xy[self.current])
            dot(p, target, theme.colors.surface if theme.signal else "#cd17191b", 15)
            dot(p, target, self.color(self.current), 5.5)
            p.setPen(QPen(QColor(theme.highlight if theme.signal else "#f6f6f5"), 1.35))
            p.setBrush(Qt.NoBrush)
            radius = 15 + 7 * self.ring.level
            p.drawEllipse(target, radius, radius)
        if focus is not None and self.area.contains(QPointF(*self.xy[focus])):
            self.callout(p, focus)
        if not self.count and self.w.searchNotice.isHidden():
            msg = tr("No mapped matches") if not self.matches.any() else tr("No sounds in this group")
            rect = QRectF(width / 2 - 110, self.area.center().y() - 18, 220, 36)
            box(p, rect, theme.colors.field if theme.signal else "#2b2d30")
            label(p, rect, msg)
        p.restore()
        self.legend(p)
        self.navigation(p)
        self.strip(p, height - footer)
        if self.prior_strip is not None:
            p.save()
            p.setOpacity(self.strip_motion.level)
            p.drawPixmap(0, height - footer, self.prior_strip)
            p.restore()

    def callout(self, p, i):
        x, y = self.xy[i]
        row = self.row(i)
        color = self.color(i)
        if i != self.current:
            dot(p, QPointF(x, y), background(), 8)
            dot(p, QPointF(x, y), color, 4.5)
        name = Path(row["name"]).stem
        parts = name.split("_")
        if row["cateid"] and len(parts) > 1 and parts[0].casefold().startswith(row["cateid"].casefold()):
            name = parts[1] or name
            if parts[-1].isdigit():
                name += "   " + parts[-1]
        p.setFont(font(13, 600))
        size = min(300, p.fontMetrics().horizontalAdvance(name) + 94)
        right = self.width() - 52 if y > self.area.bottom() - 176 else self.width() - 6
        left = max(6, min(right - size, x - size / 2))
        top = y - 61 if y > 106 or y + 60 > self.area.bottom() else y + 24
        top = max(self.area.top() + 3, top)
        r = QRectF(left, top, size, 36)
        box(p, r.translated(0, 3), "#60101214", 8)
        if theme.signal:
            box(p, r, theme.colors.field, line=theme.colors.control)
        else:
            box(p, r, "#fa303135", 8, "#595b60")
        dot(p, QPointF(left + 14, top + 18), color, 3.5)
        label(p, r.adjusted(25, 0, -60, 0), name, INK, 13, 600, Qt.AlignLeft | Qt.AlignVCenter)
        label(p, QRectF(r.right() - 61, top, 53, 36), f"{row['duration'] or 0:.2f} s", "#c0c2c6")

    def legend(self, p):
        p.setFont(font(12))
        wide = sum(p.fontMetrics().horizontalAdvance(name) + 38 for name, _ in self.groups) < self.width() - 234
        view = QRectF(10, 6, 112, 28)
        field = theme.colors.field if theme.signal else "#2c2d30"
        box(p, view, field)
        symbol(p, "space" if self.segment_mode else "folder", view.x() + 15, 20, MUTED, 15)
        label(p, view.adjusted(21, 0, -9, 0), tr("Segments") if self.segment_mode else tr("Files"))
        selector = QRectF(view.right() + 8, 6, 106 if not self.using_ucs else 88, 28)
        box(p, selector, field)
        symbol(p, "ucs" if self.using_ucs else "analyzer", selector.x() + 15, 20, MUTED, 15)
        label(p, selector.adjusted(19, 0, -14, 0), "UCS" if self.using_ucs else tr("Timbre"))
        symbol(p, "compare", selector.right() - 14, 20, MUTED, 14)
        self.controls.append((selector, "color", None, tr("Switch between timbre and UCS subcategory")))
        left = selector.right() + 12
        for code, group in enumerate(self.groups):
            name, color = group[:2]
            count = int(self.counts[code])
            on = self.solo is None or self.solo == code
            p.setFont(font(12))
            span = p.fontMetrics().horizontalAdvance(name) + 38 if wide else 27
            rect = QRectF(left, 6, span, 28)
            if self.solo == code:
                box(p, rect, theme.selection if theme.signal else "#36383c")
            dot(p, QPointF(left + 13, 20), color if on else "#67696c", 4)
            if wide:
                label(
                    p,
                    rect.adjusted(22, 0, -4, 0),
                    name,
                    "#e0e0e1" if on else MUTED,
                    12,
                    500,
                    Qt.AlignLeft | Qt.AlignVCenter,
                )
            self.controls.append((rect, "solo", code, tr("{0} · {1:,} files · Click to isolate or restore", name, count)))
            left += span
        # Keep the established color and group controls at the front of the
        # hit-test list.  The view switch is visually first, but appending it
        # here preserves existing keyboard and automation coordinates.
        self.controls.append((view, "view", None, tr("Switch between file and segment Space views")))
        if self.width() - left > 114 and (self.solo is not None or self.count != len(self.model.rows)):
            count = int(self.count)
            text = tr("{0:,} in focus", count) if self.solo is not None else tr("{0:,} mapped", count)
            label(
                p,
                QRectF(self.width() - 126, 0, 110, 40),
                text,
                MUTED,
                12,
                500,
                Qt.AlignRight | Qt.AlignVCenter,
            )

    def navigation(self, p):
        step = min(32, (self.area.height() - 6) / 3)
        height = 3 * step + 2
        end = self.area.bottom() - min(12, (self.area.height() - height) / 2)
        x = self.width() - 44
        r = QRectF(x, end - height, 32, height)
        field = theme.colors.field if theme.signal else "#ee28292c"
        box(p, r, field, 8, theme.colors.line if theme.signal else "#404145")
        for j, (key, action, tip) in enumerate(
            [("plus", "in", tr("Zoom in")), ("minus", "out", tr("Zoom out")), ("fit_space", "fit", tr("Fit all sounds"))]
        ):
            target = QRectF(x, r.y() + 1 + j * step, 32, step)
            symbol(p, key, target.center().x(), target.center().y(), "#d7d9dc", 17)
            self.controls.append((target, action, None, tip))
        if self.zoom > 1:
            scale_rect = QRectF(x - 58, end - 27, 50, 26)
            box(p, scale_rect, field)
            label(p, scale_rect, f"{self.zoom:.1f}×", INK)

    def _strip_slots(self):
        return max(2, min(13, (self.width() - 94) // 80))

    def _follow_comparison(self):
        slots = self._strip_slots()
        offset = min(self.strip_offset, max(0, len(self.neighbors) - slots))
        if self.current in self.neighbors:
            position = self.neighbors.index(self.current)
            offset = max(0, position - slots + 1, min(offset, position - 1))
        if offset != self.strip_offset:
            self.strip_offset = offset
            self.controls = [control for control in self.controls if control[1] != "compare"]

    def _step_comparison(self, step):
        if not self.neighbors or self.current not in self.neighbors:
            return
        position = (self.neighbors.index(self.current) + step) % len(self.neighbors)
        self.hover = None
        self.strip_motion.stop()
        self._release_strip()
        self.choose(self.neighbors[position], compare=True)

    def strip(self, p, y):
        width = self.width()
        height = self.height() - y
        pad = 10 if height == 62 else 6 if height == 44 else 4
        p.fillRect(QRectF(0, y, width, 1), QColor("#343537"))
        label(p, QRectF(13, y, 62, height), tr("Similar"), "#dddddf", 13, 600)
        if not self.neighbors:
            if self.prior_strip is not None:
                return  # Avoid flashing a loading label through the previous waveforms.
            label(
                p,
                QRectF(90, y, width - 100, height),
                tr("Finding similar sounds…") if self.reference is not None else tr("Select a sound to compare"),
                MUTED,
                12,
                500,
                Qt.AlignVCenter | Qt.AlignLeft,
            )
            return
        slots = self._strip_slots()
        step = (width - 94) / slots
        start = self.strip_offset + 1
        visible = [self.neighbors[0], *self.neighbors[start:start + slots - 1]]
        for pos, i in enumerate(visible):
            rect = QRectF(84 + step * pos, y + pad, step - 6, height - 2 * pad)
            color = self.color(i)
            active = self.current == i
            surface = theme.blend("#242527", color, 0.17) if active else "#252628"
            if theme.signal:
                box(p, rect, theme.selection if active else theme.colors.field, line=theme.highlight if active else None)
            else:
                box(p, rect, surface, 6, "#d4d5d5" if active else None)
            if active and self.ring.level:
                box(p, rect, motion.accent(.25 * self.ring.level), 0 if theme.signal else 6)
            if pos == 0:
                symbol(p, "lock", rect.left() + 11, rect.center().y(), INK, 13)
            bounds = rect.adjusted(22 if pos == 0 else 7, 5, -7, -5)
            row = self.row(i)
            peaks = self.model.thumbnail(row, packed=True)
            if len(peaks):
                lines = self.w._wf_delegate._lines(
                    int(self.positions[i]), peaks, int(bounds.width()), int(bounds.height())
                )
                p.save()
                p.translate(bounds.topLeft())
                ink = color if active or self.hover == i else theme.blend(color, "#9b9d9f", 0.43)
                p.setPen(QPen(QColor(ink), 1))
                p.drawLines(lines)
                p.restore()
            else:
                label(p, bounds, Path(row["name"]).stem, MUTED, 11)
            tip = (tr("Reference · ") if pos == 0 else "") + row["name"]
            tip += "\n" + tr("Wheel or arrow keys to compare · Drag across cards to audition")
            self.controls.append((rect, "compare", i, tip))

    def hit(self, point):
        for rect, action, value, tip in self.controls:
            if rect.contains(point):
                return action, value, tip
        if self.layer is not None and len(self.targets) and self.area.contains(point):
            distances = (self.screen_x - point.x()) ** 2 + (self.screen_y - point.y()) ** 2
            closest = distances.argmin()
            if distances[closest] <= 100:
                i = int(self.targets[closest])
                return "pick", i, self.row(i)["name"]
        return "pan", None, tr("Drag empty space to pan · Wheel to zoom · Drag across sounds to audition")

    def _zoom_frame(self, progress):
        self.zoom = self._zoom_start + (self._zoom_target - self._zoom_start) * progress
        self.offset = self._offset_start + (self._offset_target - self._offset_start) * progress
        self.constrain()

    def _button_zoom(self, factor):
        base = self._zoom_target if self.zoom_motion.running and factor else self.zoom
        self._zoom_start = self.zoom
        self._zoom_target = float(np.clip(base * factor, 1, 64))
        if self._zoom_target == self.zoom:
            self.zoom_motion.stop()
            return
        self._offset_start = self.offset.copy()
        self._offset_target = self.offset * (self._zoom_target / self.zoom)
        self.zoom_motion.to(1, motion.MAP_MS, start=0.)

    def zoom_at(self, center, factor):
        self.zoom_motion.stop()
        new = np.clip(self.zoom * factor, 1, 64)
        self.offset = center - self.center - (center - self.center - self.offset) * new / self.zoom
        self.zoom = new
        self.constrain()

    def constrain(self):
        self.colors_motion.stop()
        self._release_layer()
        extent = np.array([self.width(), self.area.height()]) * (self.zoom - 1) / 2
        self.offset = np.clip(self.offset, -extent, extent)
        self.layer = self.hover = None
        self.update()

    def wheelEvent(self, e):
        if self.index is not None and self.neighbors and e.position().y() >= self.height() - self._footer_height():
            pixels = e.pixelDelta()
            delta = pixels if not pixels.isNull() else e.angleDelta()
            movement = delta.x() if abs(delta.x()) > abs(delta.y()) else delta.y()
            self._wheel_delta -= movement / (40 if not pixels.isNull() else 120)
            steps = int(self._wheel_delta)
            if steps:
                self._wheel_delta -= steps
                self._step_comparison(steps)
            e.accept()
        elif self.index is not None and self.area.contains(e.position()):
            self.zoom_at(np.array(e.position().toTuple()), 1.2 ** (e.angleDelta().y() / 120))
            e.accept()
        else:
            e.ignore()

    def mousePressEvent(self, e):
        self.setFocus()
        if self.index is None:
            return
        if self.layer is None:
            self.draw_map()
        action, value, _ = self.hit(e.position())
        if e.button() == Qt.MiddleButton:
            action = "pan"
        elif e.button() != Qt.LeftButton:
            return
        if action not in ("in", "out", "fit"):
            self.zoom_motion.stop()
        if action == "pan":
            self.drag = (e.position(), self.offset.copy())
            self.setCursor(Qt.ClosedHandCursor)
        elif action in ("pick", "compare"):
            self.hover = None
            if action == "compare":
                self.strip_motion.stop()
                self._release_strip()
            self.choose(value, compare=action == "compare", feedback=True)
            self.drag = "sweep" if action == "pick" else "compare"
        elif action == "color":
            self.using_ucs = not self.using_ucs
            self.solo = None
            self.recolor(animate=True)
            self.reset_reference()
        elif action == "view":
            self.segment_mode = not self.segment_mode
            self.rebuild()
        elif action == "solo":
            self.solo = None if self.solo == value else value
            self.recolor(animate=True)
            self.reset_reference()
        elif action in ("in", "out", "fit"):
            self._button_zoom({"in": 1.35, "out": 1 / 1.35, "fit": 0}[action])

    def mouseMoveEvent(self, e):
        if isinstance(self.drag, tuple):
            start, offset = self.drag
            self.offset = offset + np.array((e.position() - start).toTuple())
            self.constrain()
            return
        action, value, tip = self.hit(e.position())
        if self.preparing or self.index is None:
            tip = ""
        if self.toolTip() != tip:
            self.setToolTip(tip)
        self.setCursor(
            Qt.PointingHandCursor if action != "pan" else Qt.OpenHandCursor if self.zoom > 1 else Qt.ArrowCursor
        )
        if self.drag in ("sweep", "compare"):
            target = "pick" if self.drag == "sweep" else "compare"
            self.pending = value if action == target and value != self.current else None
            if self.pending is not None and self.ring.level:
                self.ring.snap()
                self.strip_motion.stop()
                self._release_strip()
            if self.pending is not None and not self.sweep_timer.isActive():
                remaining = 40 - (time.monotonic() - self.last_pick) * 1000
                if remaining <= 0:
                    self.sweep()
                else:
                    self.sweep_timer.start(max(1, round(remaining)))
            return
        hover = value if action in ("pick", "compare") else None
        if hover != self.hover:
            self.hover = hover
            self.update()

    def sweep(self):
        if self.pending is not None and self.drag in ("sweep", "compare"):
            self.choose(self.pending, compare=self.drag == "compare")
        self.pending = None

    def mouseReleaseEvent(self, e):
        self.sweep_timer.stop()
        self.pending = None
        if self.drag in ("sweep", "compare"):
            action, value, _ = self.hit(e.position())
            target = "pick" if self.drag == "sweep" else "compare"
            if action == target and value != self.current:
                self.choose(value, compare=self.drag == "compare")
        self.drag = None
        self.unsetCursor()
        if self.deferred_map is not None:
            self.accept_map(*self.deferred_map)

    def leaveEvent(self, e):
        self.hover = self.pending = None
        self.update()

    def event(self, event):
        if (event.type() == QEvent.ShortcutOverride and event.key() in (Qt.Key_Left, Qt.Key_Right)
                and not event.modifiers() and self.current in self.neighbors):
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Up, Qt.Key_Down, Qt.Key_Left, Qt.Key_Right) and self.current in self.neighbors:
            self._step_comparison(1 if e.key() in (Qt.Key_Down, Qt.Key_Right) else -1)
        elif e.key() == Qt.Key_Escape:
            self.solo = None
            self.recolor()
            self.reset_reference()
            self.zoom_at(self.center, 0)
        else:
            super().keyPressEvent(e)
