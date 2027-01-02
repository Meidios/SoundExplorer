from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from unicodedata import bidirectional

import numpy as np
from PySide6.QtCore import (
    QBuffer,
    QIODevice,
    QLine,
    QPointF,
    QRect,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QImageReader,
    QPainter,
    QPen,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import (
    QStyle,
    QStyledItemDelegate,
)

from soundexplorer_core.storage import normalize_path
from soundexplorer_services.preview import read_artwork

from . import theme
from .controls import elide_filename
from .icons import icon, renderer
from .results import (
    COL_BRIGHTNESS,
    COL_COVER,
    COL_DURATION,
    COL_FILENAME,
    COL_HARMONICITY,
    COL_LIBRARY,
    COL_LOUDNESS,
    COL_NOISINESS,
    COL_RATE,
    COL_WAVEFORM,
    LEFT_ALIGNMENT,
    RIGHT_ALIGNED,
    RIGHT_ALIGNMENT,
)
from .waveform import _waveform_arrays


def paint_background(painter, option, index, table):
    if theme.signal:
        rect = option.rect
        if option.state & QStyle.State_Selected:
            if index.row() == table.currentRow():
                painter.fillRect(rect, QColor(theme.highlight))
                return True
            painter.fillRect(rect, QColor(theme.result_selection))
            if rect.left() <= 0 <= rect.right():
                painter.fillRect(0, rect.top(), 3, rect.height(), QColor(theme.highlight))
        elif index.row() == table.hovered_row:
            painter.fillRect(rect, QColor(theme.colors.hover))
        painter.fillRect(rect.left(), rect.bottom(), rect.width(), 1, QColor(theme.SIGNAL_ROW_LINE))
        return False
    if option.state & QStyle.State_Selected:
        background = QColor(theme.result_selection)
        if theme.graphite and index.column() == COL_WAVEFORM:
            background = QColor.fromHsl(0, 0, background.lightness())
        painter.fillRect(option.rect, background)
        if index.column() == COL_FILENAME:
            rect = option.rect
            painter.fillRect(rect.left(), rect.top() + 3, 3, rect.height() - 6, QColor(theme.highlight))
    elif index.row() == table.hovered_row:
        painter.fillRect(option.rect, QColor(theme.colors.hover))
    rect = option.rect
    line = "#303030" if theme.graphite else theme.colors.line
    painter.fillRect(rect.left(), rect.bottom(), rect.width(), 1, QColor(line))
    return False


def _cover_thumbnail(custom, path):
    if custom:
        reader = QImageReader(path)
    else:
        data = read_artwork(path)
        if not data:
            return None
        buffer = QBuffer()
        buffer.setData(data)
        buffer.open(QIODevice.ReadOnly)
        reader = QImageReader(buffer)
    size = reader.size()
    if size.isEmpty():
        return None
    if max(size.width(), size.height()) > 96:
        reader.setScaledSize(size.scaled(96, 96, Qt.KeepAspectRatio))
    image = reader.read()
    return None if image.isNull() else image


class CoverDelegate(QStyledItemDelegate):
    _loaded = Signal(object, object)
    _workers = 2

    def __init__(self, table, panel):
        super().__init__(table)
        self.table = table
        self.panel = panel
        self._pool = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix="cover")
        self._cache = OrderedDict()
        self._pending = set()
        self._loaded.connect(self._accept, Qt.QueuedConnection)
        panel.coverChanged.connect(self._chosen)
        table.model().modelReset.connect(self._cache.clear)

    def close(self, shutdown):
        shutdown.stop_pool(self._pool)
        self._pool = None

    def _load(self, key):
        try:
            image = _cover_thumbnail(*key)
        except Exception:
            # Missing media or malformed embedded artwork leaves just this cell blank.
            image = None
        self._loaded.emit(key, image)

    def _chosen(self, path, image):
        self._store((True, path), image)

    def _accept(self, key, image):
        self._pending.discard(key)
        # A manual selection can replace an image at the same path during a read.
        if key not in self._cache:
            self._store(key, image)

    def _store(self, key, image):
        self._cache[key] = image
        self._cache.move_to_end(key)
        if len(self._cache) > 512:
            self._cache.popitem(last=False)
        table = self.table
        if self._pool and not table.isColumnHidden(COL_COVER):
            viewport = table.viewport()
            viewport.update(table.columnViewportPosition(COL_COVER), 0, table.columnWidth(COL_COVER), viewport.height())

    def _lookup(self, key):
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        # Repaint requests the next visible cells. Never queue a backlog while scrolling.
        if self._pool and key not in self._pending and len(self._pending) < self._workers:
            self._pending.add(key)
            self._pool.submit(self._load, key)
        return None

    def paint(self, painter, option, index):
        paint_background(painter, option, index, self.table)
        path = index.model().rows[index.row()]["path"]
        library = index.siblingAtColumn(COL_LIBRARY).data()
        custom = self.panel.cover_path(path, library)
        key = (True, custom)
        if not custom or (key in self._cache and self._cache[key] is None):
            key = (False, path)
        image = self._lookup(key)
        if image is None:
            return
        bounds = option.rect.adjusted(2, 2, -2, -2)
        target = QRect()
        target.setSize(image.size().scaled(bounds.size(), Qt.KeepAspectRatio))
        target.moveCenter(bounds.center())
        painter.save()
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.drawImage(target, image)
        painter.restore()


class ResultDelegate(QStyledItemDelegate):
    def __init__(self, table, view):
        super().__init__(view)
        self.table = table
        self._layouts = OrderedDict()
        self._font = None
        self._signal = theme.signal
        table.model().modelReset.connect(self._layouts.clear)

    def _filename_label(self, text, metrics, width):
        pattern = self.table.match_pattern
        if not pattern:
            return elide_filename(text, metrics, width)
        if metrics.horizontalAdvance(text) <= width:
            return text
        matches = list(pattern.finditer(text))
        if not matches:
            return elide_filename(text, metrics, width)

        def keeps_matches(label):
            return all(match[0] in label for match in matches)

        def elide(label):
            middle = metrics.elidedText(label, Qt.ElideMiddle, width)
            return middle if keeps_matches(middle) else metrics.elidedText(label, Qt.ElideRight, width)

        first = matches[0]
        if not first.start():
            return elide(text)
        if metrics.horizontalAdvance(text[:first.end()] + "…") <= width * .6:
            with_prefix = elide(text)
            if keeps_matches(with_prefix):
                return with_prefix
        return elide("…" + text[first.start():])

    def _matched_label(self, painter, rect, text, font, inverted=False, *, metadata=False):
        pattern = self.table.match_pattern
        if not (self.table.highlight_text or self.table.highlight_background):
            return False
        if not pattern or not pattern.search(text):
            return False
        layout = QTextLayout(text, font, self.table)
        options = layout.textOption()
        options.setWrapMode(QTextOption.NoWrap)
        layout.setTextOption(options)
        spans = []
        for match in pattern.finditer(text):
            span = QTextLayout.FormatRange()
            # Qt positions count UTF-16 code units.
            span.start = len(text[:match.start()].encode("utf-16-le")) // 2
            span.length = len(match[0].encode("utf-16-le")) // 2
            if theme.signal and (inverted or metadata):
                # The same term can repeat down several columns. Keep the filename primary.
                if self.table.highlight_text:
                    span.format.setForeground(QColor(theme.SIGNAL_INK if inverted else theme.colors.ink))
                    span.format.setFontWeight(QFont.DemiBold)
                    span.format.setFontUnderline(True)
                if self.table.highlight_background:
                    span.format.setBackground(QColor(theme.SIGNAL_INK if inverted else theme.colors.hover))
                    span.format.setForeground(QColor(theme.highlight if inverted else theme.colors.ink))
                spans.append(span)
                continue
            if self.table.highlight_text:
                ink = theme.SIGNAL_INK if inverted and not self.table.highlight_background else theme.highlight
                span.format.setForeground(QColor(ink))
                span.format.setFontWeight(QFont.DemiBold)
                if inverted:
                    span.format.setFontUnderline(True)
            if self.table.highlight_background:
                span.format.setBackground(QColor(theme.selection))
                if inverted and not self.table.highlight_text:
                    span.format.setForeground(QColor(theme.colors.ink))
            spans.append(span)
        layout.setFormats(spans)
        layout.beginLayout()
        line = layout.createLine()
        line.setLineWidth(rect.width())
        layout.endLayout()
        layout.draw(painter, QPointF(rect.left(), rect.y() + (rect.height() - line.rect().height()) / 2))
        return True

    def _draw_label(self, painter, rect, column, text, font):
        # Short labels (formats, categories, durations, etc.) repeat across
        # rows. Cache glyph layout, never the background or foreground colour.
        width = rect.width()
        if not text or width <= 0:
            return
        key = (column, text, width)
        cached = self._layouts.get(key)
        if cached is None:
            painter.setFont(font)
            label = painter.fontMetrics().elidedText(text, Qt.ElideRight, width)
            if not label:
                return
            right = column in RIGHT_ALIGNED
            # Let drawText keep its own tab, line break and bidi handling.
            if (
                len(text) > 256
                or not text.isprintable()
                or (not text.isascii() and any(bidirectional(c) in ("R", "AL", "AN") for c in text))
            ):
                painter.drawText(rect, RIGHT_ALIGNMENT if right else LEFT_ALIGNMENT, label)
                return
            layout = QTextLayout(label, font, self.table)
            options = QTextOption(Qt.AlignRight if right else Qt.AlignLeft)
            options.setWrapMode(QTextOption.NoWrap)
            options.setFlags(QTextOption.IncludeTrailingSpaces)
            layout.setTextOption(options)
            layout.setCacheEnabled(True)
            layout.beginLayout()
            line = layout.createLine()
            line.setLineWidth(width)
            layout.endLayout()
            # Match drawText's fractional line height. QTextLine.height() rounds it up.
            cached = self._layouts[key] = (layout, line.rect().height())
            if len(self._layouts) > 256:
                self._layouts.popitem(last=False)
        else:
            self._layouts.move_to_end(key)
        layout, height = cached
        layout.draw(painter, QPointF(rect.x(), rect.y() + (rect.height() - height) / 2))

    def paint(self, painter, option, index):
        painter.save()
        painter.setClipRect(option.rect, Qt.IntersectClip)
        inverted = paint_background(painter, option, index, self.table)
        rect = option.rect.adjusted(6, 0, -6, 0)
        column = index.column()
        model = index.model()
        row = model.rows[index.row()]
        from .results import PERSONAL_COLUMNS
        if column in PERSONAL_COLUMNS:
            from .personal import paint_personal
            paint_personal(painter, option, index, inverted=inverted)
            painter.restore()
            return
        name = column == COL_FILENAME
        playing = row["path"] == self.table.playing_path
        if name and playing:
            glyph = QRect(rect.left(), rect.center().y() - 7, 15, 15)
            if theme.signal:
                renderer("play", theme.SIGNAL_INK if inverted else theme.SIGNAL_CURSOR).render(painter, glyph)
            elif inverted:
                renderer("play", theme.SIGNAL_INK).render(painter, glyph)
            else:
                icon("play").paint(painter, glyph, Qt.AlignCenter, QIcon.Normal, QIcon.On)
            rect.setLeft(rect.left() + 20)
        if inverted:
            ink = theme.SIGNAL_INK
        elif theme.graphite and (playing or option.state & QStyle.State_Selected):
            ink = theme.highlight if name else "#f1f6e8"
        elif playing and not theme.signal:
            ink = theme.highlight
        elif not playing and row["path"] in self.table.played_paths:
            ink = theme.colors.disabled
        else:
            ink = theme.colors.muted if (theme.graphite or theme.signal) and not name else theme.colors.ink
        painter.setPen(QColor(ink))
        text = model.display_text(row, column)
        if inverted and not name and option.widget is self.table:
            edge = self.table.viewport().width()
            # Decorate the trailing margin only if the complete label still fits.
            if edge - 2 <= option.rect.right() < edge + 2 and rect.width() > option.fontMetrics.horizontalAdvance(text) + 32:
                theme.paint_stripes(painter, edge, rect.top(), rect.height(), theme.SIGNAL_INK)
                rect.adjust(0, 0, -28, 0)
        if name:
            font = QFont(option.font)
            if inverted:
                font.setWeight(QFont.DemiBold)
            painter.setFont(font)
            text = self._filename_label(text, painter.fontMetrics(), max(0, rect.width()))
            if not self._matched_label(painter, rect, text, font, inverted):
                painter.drawText(rect, LEFT_ALIGNMENT, text)
        elif self.table.match_pattern and column not in RIGHT_ALIGNED and self.table.match_pattern.search(text):
            painter.setFont(option.font)
            label = painter.fontMetrics().elidedText(text, Qt.ElideRight, max(1, rect.width()))
            if not self._matched_label(painter, rect, label, option.font, inverted, metadata=True):
                painter.drawText(rect, LEFT_ALIGNMENT, label)
        else:
            if self._font != option.font or self._signal != theme.signal:
                self._signal = theme.signal
                self._layouts.clear()
                self._font = QFont(option.font)
                self._numeric = theme.numeric_font(self.table)
            font = self._numeric if column in (COL_RATE, COL_DURATION, COL_LOUDNESS) else self._font
            self._draw_label(painter, rect, column, text, font)
        painter.restore()


class MarkDelegate(QStyledItemDelegate):
    def __init__(self, marked_set, parent=None):
        super().__init__(parent)
        self._marked = marked_set
        self._icons = {}

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        inverted = paint_background(painter, option, index, self.parent())
        path = index.model().rows[index.row()]["path"]
        is_m = normalize_path(path) in self._marked if path else False
        rect = QRect(0, 0, 18, 18)
        rect.moveCenter(option.rect.center())
        dpr = painter.device().devicePixelRatioF()
        state = QIcon.On if is_m else QIcon.Off
        symbol = icon("check_box" if is_m else "empty_box")
        if inverted:
            renderer("check_box" if is_m else "empty_box", theme.SIGNAL_INK).render(painter, rect)
        elif dpr.is_integer():
            color = theme.highlight if is_m else theme.colors.ink
            cached = self._icons.get(is_m)
            if not cached or cached[:2] != (dpr, color):
                cached = self._icons[is_m] = (dpr, color, symbol.pixmap(rect.size(), dpr, QIcon.Normal, state))
            painter.drawPixmap(rect.topLeft(), cached[2])
        else:
            # A fractional grid can place the icon between physical pixels.
            symbol.paint(painter, rect, Qt.AlignCenter, QIcon.Normal, state)
        painter.restore()


class WaveformDelegate(QStyledItemDelegate):
    def __init__(self, table):
        super().__init__(table)
        self._geometry = OrderedDict()
        table.model().modelReset.connect(self._geometry.clear)

    def _lines(self, row, peaks, width, height):
        # A thumbnail replacement supplies a new peaks object. Keep the
        # reference with its geometry so a recycled row number cannot hit.
        cached = self._geometry.get(row)
        if cached and cached[0] is peaks and cached[1:3] == (width, height):
            self._geometry.move_to_end(row)
            return cached[3]
        positive, negative = _waveform_arrays(peaks)
        if not len(positive):
            return []
        w = width - 4
        target = max(1, min(8192, w))
        if len(positive) > target:
            edges = np.linspace(0, len(positive), target + 1, dtype=np.int64)
            positive = np.maximum.reduceat(positive, edges[:-1])
            negative = np.minimum.reduceat(negative, edges[:-1])
        elif len(positive) < target:
            anchors = np.rint(np.linspace(0, target - 1, len(positive)))
            pixels = np.arange(target)
            positive = np.interp(pixels, anchors, positive)
            negative = np.interp(pixels, anchors, negative)
        step = w / len(positive)
        mx = max(float(np.max(np.abs(positive))), float(np.max(np.abs(negative))), 1e-9)
        lines = []
        for i, (upper, lower) in enumerate(zip(positive, negative)):
            x = 2 + int(i * step)
            top = height / 2 - (float(upper) / mx) * (height * 0.38)
            bottom = height / 2 - (float(lower) / mx) * (height * 0.38)
            lines.append(QLine(x, int(top), x, int(bottom)))
        self._geometry[row] = (peaks, width, height, lines)
        self._geometry.move_to_end(row)
        if len(self._geometry) > 256:
            self._geometry.popitem(last=False)
        return lines

    def paint(self, painter, option, index):
        painter.save()
        inverted = paint_background(painter, option, index, self.parent())
        model = index.model()
        row = model.rows[index.row()]
        peaks = model.thumbnail(row, packed=True)
        if len(peaks):
            r = option.rect
            lines = self._lines(index.row(), peaks, r.width(), r.height())
            if lines:
                ink = theme.SIGNAL_INK if inverted else theme.colors.muted
                if theme.graphite:
                    from .personal import SWATCHES
                    ink = SWATCHES.get(model.note(row["path"])[1], theme.GRAPHITE_WAVE_INK)
                painter.setPen(QPen(QColor(ink), 1))
                painter.translate(r.topLeft())
                painter.drawLines(lines)
                table = self.parent()
                if row["path"] == table.playing_path:
                    x = round(table.progress * (r.width() - 4)) + 2
                    if theme.signal:
                        painter.fillRect(x - 1, 2, 3, r.height() - 4, QColor(theme.SIGNAL_INK))
                        painter.setPen(QColor(theme.SIGNAL_CURSOR))
                    else:
                        painter.setPen(QColor(theme.GRAPHITE_CURSOR if theme.graphite else theme.highlight))
                    painter.drawLine(x, 2, x, r.height() - 3)
                    if theme.signal:
                        painter.restore()
                        return
                    painter.setClipRect(0, 0, x, r.height())
                    if theme.graphite:
                        painter.setPen(QColor(theme.blend(ink, theme.CANVAS, 0.43)))
                    painter.drawLines(lines)
        painter.restore()


class PercentBarDelegate(QStyledItemDelegate):
    GRAPHITE_FILLS = {COL_BRIGHTNESS: "#b9cb9f", COL_HARMONICITY: "#8ebdca", COL_NOISINESS: "#d7ae73"}

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        paint_background(painter, option, index, self.parent())
        value = index.data(Qt.UserRole)
        track = option.rect.adjusted(4, 0, -4, 0)
        if not track.isEmpty() and isinstance(value, (int, float)) and value >= 0:
            font = theme.numeric_font(option.widget or self.parent())
            track.setHeight(min(track.height(), font.pixelSize() + 2))
            track.moveCenter(option.rect.center())
            colors = theme.colors
            track_color = colors.hover if colors == theme.PALETTES["contrast"] else colors.line
            fill_color = theme.highlight
            if theme.graphite:
                track_color = "#393939"
                fill_color = self.GRAPHITE_FILLS[index.column()]
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(track_color))
            radius = 0 if theme.signal else 5 if theme.graphite else 2
            painter.drawRoundedRect(track, radius, radius)

            text = f"{value:.0f}%"
            painter.setFont(font)
            painter.setPen(QColor(colors.ink))
            painter.drawText(track, Qt.AlignCenter, text)

            # Repaint only the filled part of the label in the contrasting color.
            fill_width = round(track.width() * min(value, 100) / 100)
            if fill_width:
                fill = QRect(track)
                fill.setWidth(fill_width)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(fill_color))
                painter.drawRoundedRect(fill, radius, radius)
                painter.setClipRect(fill, Qt.IntersectClip)
                painter.setPen(QColor(colors.background))
                painter.drawText(track, Qt.AlignCenter, text)
        painter.restore()


class DragHandleDelegate(QStyledItemDelegate):
    """Draws ≡ drag handle on right side of each item."""

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        r = option.rect
        hx = r.right() - 26
        cy = r.center().y()
        painter.setPen(QPen(QColor(theme.colors.control), 1.5, Qt.SolidLine, Qt.RoundCap))
        for dy in [-4, 0, 4]:
            painter.drawLine(hx, cy + dy, hx + 16, cy + dy)
        painter.restore()


# ═══════════════════════════════════════════════════════════════
