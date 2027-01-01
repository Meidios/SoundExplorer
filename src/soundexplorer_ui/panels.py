import json
import math
import os

from PySide6.QtCore import (
    QEvent,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QIcon,
    QPainter,
    QPen,
    QPixmap,
    QTextOption,
)
from PySide6.QtWidgets import (
    QApplication,
    QDial,
    QFileDialog,
    QGridLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QVBoxLayout,
    QWidget,
)

from . import motion, theme
from .controls import ElidedLabel
from .i18n import tr
from .icons import icon

METADATA_FIELDS = (
    ("keywords", "Keywords"),
    ("title", "Title"),
    ("artist", "Artist"),
    ("descr", "Description"),
    ("category", "Category"),
    ("subcategory", "Subcategory"),
    ("cateid", "Category ID"),
    ("library", "Library"),
)


class ZoomSlider(QSlider):
    def __init__(self, p=None):
        super().__init__(Qt.Vertical, p)
        self.setRange(0, 190)
        self.setValue(0)
        self.setFixedWidth(20)

    def mouseDoubleClickEvent(self, event):
        self.setValue(0)
        event.accept()

    def zoom_factor(self):
        return 1.0 + self.value() * 0.1

    def set_zoom_factor(self, f):
        self.blockSignals(True)
        self.setValue(max(0, round((f - 1.0) * 10)))
        self.blockSignals(False)


class PositionSlider(QSlider):
    """A track click places the thumb at the pointer, then continues as a drag."""

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            option = QStyleOptionSlider()
            self.initStyleOption(option)
            handle = self.style().subControlRect(QStyle.CC_Slider, option, QStyle.SC_SliderHandle, self)
            if not handle.contains(event.position().toPoint()):
                pos = round(event.position().x() - handle.width() / 2)
                value = QStyle.sliderValueFromPosition(
                    self.minimum(), self.maximum(), pos, self.width() - handle.width(), option.upsideDown
                )
                self.setValue(value)
        super().mousePressEvent(event)


class VolumeSlider(PositionSlider):
    def __init__(self, p=None):
        super().__init__(Qt.Horizontal, p)
        self.setRange(0, 100)
        self.setValue(100)
        self.setMinimumWidth(42)
        self.setMaximumWidth(100)

    def mouseDoubleClickEvent(self, event):
        self.setValue(100)
        event.accept()


class SpeedDial(QDial):
    resetRequested = Signal()
    HALF_TRAVEL = 160

    def __init__(self, p=None):
        super().__init__(p)
        self.setRange(1, 400)
        self.setValue(100)
        self.setFixedSize(36, 36)
        self.setCursor(Qt.SizeVerCursor)
        self._origin = None

    def _position(self):
        # Give each side half the arc and nearly equal sensitivity around unity.
        delta = self.value() - 100
        if delta <= 0:
            return delta / 99
        return (math.sqrt(1 + 8 * delta / 100) - 1) / 4

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            event.ignore()
            return
        self._origin = event.position()
        self._start = self._position()
        self._moved = False
        self.setSliderDown(True)

    def _drag(self, position):
        delta = self._origin - position
        if delta.manhattanLength() >= 3:
            self._moved = True
        if not self._moved:
            return
        t = max(-1, min(1, self._start + delta.y() / self.HALF_TRAVEL))
        value = 100 + (99 * t if t < 0 else 100 * t + 200 * t * t)
        self.setValue(round(value))

    def mouseMoveEvent(self, event):
        if self._origin is not None and event.buttons() & Qt.LeftButton:
            self._drag(event.position())

    def mouseReleaseEvent(self, event):
        if self._origin is None or event.button() != Qt.LeftButton:
            return
        self._drag(event.position())
        reset = not self._moved and self.rect().adjusted(7, 7, -7, -7).contains(self._origin.toPoint())
        self._origin = None
        self.setSliderDown(False)
        if reset:
            self.resetRequested.emit()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.resetRequested.emit()

    def paintEvent(self, event):
        ring = self.rect().adjusted(3, 3, -3, -3)
        angle = 150 * self._position()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            keyboard = self.hasFocus() and self.window().testAttribute(Qt.WA_KeyboardFocusChange)
            track = theme.colors.ink if keyboard else theme.colors.control
            painter.setPen(QPen(QColor(track), 3, Qt.SolidLine, Qt.RoundCap))
            painter.drawArc(ring, 240 * 16, -300 * 16)
            painter.setPen(QPen(QColor(theme.highlight), 3, Qt.SolidLine, Qt.RoundCap))
            if angle:
                painter.drawArc(ring, 90 * 16, -round(angle * 16))
            painter.translate(self.width() / 2, self.height() / 2)
            painter.rotate(angle - 90)
            painter.setPen(QPen(QColor(theme.highlight), 5, Qt.SolidLine, Qt.RoundCap))
            painter.drawPoint(15, 0)


class DetailReader(QPlainTextEdit):
    """Size to wrapped text, leaving exceptionally long fields scrollable."""

    def __init__(self, parent, max_lines):
        super().__init__(parent)
        self.max_lines = max_lines
        self.document().setDocumentMargin(1)
        if not max_lines:
            self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.textChanged.connect(self.fit_height)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.fit_height()

    def fit_height(self):
        document = self.document()
        layout = document.documentLayout()
        limit = self.max_lines * self.fontMetrics().lineSpacing()
        height = 0
        block = document.firstBlock()
        while block.isValid():
            height += layout.blockBoundingRect(block).height()
            if limit and height >= limit:
                height = limit
                break
            block = block.next()
        self.setFixedHeight(round(height) + 2 * round(document.documentMargin()) + 2 * self.frameWidth() + 4)


class FileInfoPanel(QWidget):
    coverChanged = Signal(str, object)
    showLibrary = Signal(str, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.stack = QVBoxLayout(self)
        self.stack.setContentsMargins(0, 0, 0, 0)
        self.stack.setSpacing(5)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setMinimumHeight(56)
        self.setFocusProxy(self.scroll)
        self.stack.addWidget(self.scroll, 1)
        self.setMinimumWidth(268)
        self.setMaximumWidth(420)
        self._inner = QWidget()
        self._inner.setObjectName("details")
        self._layout = QVBoxLayout(self._inner)
        self._layout.setContentsMargins(10, 10, 10, 10)
        self._layout.setSpacing(4)
        self._layout.addStretch()
        self.scroll.setWidget(self._inner)
        self.scroll.setObjectName("infoPanel")
        self.collapsed = {tr("Raw Metadata")}
        self._sections = {}
        self._readers = {}
        self._message = self._label("", True)
        self._add(self._message)
        self._covers = {}
        self._cover_key = ""
        self._custom_cover = None
        self.cover = QPushButton()
        self.cover.setAccessibleName(tr("Show in Library"))
        self.cover.setToolTip(tr("Show in Library"))
        self.cover.setCursor(Qt.PointingHandCursor)
        self.cover.setFlat(True)
        self.cover.clicked.connect(lambda: self.showLibrary.emit(self.path, self.database))
        self._add(self.cover)
        self._empty()

    def set_personal(self, personal):
        self.personal = personal
        self._section(tr("Personal")).addWidget(personal, 0, 0, 1, 2)
        self._empty()

    def set_equalizer(self, eq):
        self.eq = eq
        self.stack.addWidget(eq)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "eq"):
            height = max(self.eq.minimumSizeHint().height(), min(310, round(self.height() * .34)))
            self.eq.setFixedHeight(height)

    def _add(self, widget):
        self._layout.insertWidget(self._layout.count() - 1, widget)

    def _empty(self, message=None):
        if message is None:
            message = tr("No file selected")
        # Changing selection must not queue the entire inspector for destruction
        # while the next preview is waiting to start playback.
        self.path = None
        if hasattr(self, "personal"):
            self.personal.hide()
        self.database = None
        self.cover.setIcon(QIcon())
        self.cover.hide()
        for header, toggle, body, grid in self._sections.values():
            motion.disclosure(toggle, body, toggle.isChecked(), animate=False, size=True)
            header.hide()
            body.hide()
        self._message.setText(message)
        self._message.show()
        self.scroll.verticalScrollBar().setValue(0)

    @staticmethod
    def _label(value, secondary=False):
        label = QLabel(str(value))
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        if secondary:
            label.setObjectName("secondary")
        return label

    def _section(self, title, *, copy_path=False):
        if title in self._sections:
            header, toggle, body, grid = self._sections[title]
            while grid.count():
                widget = grid.takeAt(0).widget()
                widget.hide()
                if not isinstance(widget, QPlainTextEdit):
                    widget.deleteLater()
            header.show()
            motion.disclosure(toggle, body, toggle.isChecked(), animate=False, size=True)
            return grid
        header = QWidget()
        bar = QGridLayout(header)
        bar.setContentsMargins(0, 0, 0, 0)
        toggle = QPushButton(title)
        toggle.setObjectName("disclosure")
        toggle.setCheckable(True)
        toggle.setChecked(title not in self.collapsed)
        bar.addWidget(toggle, 0, 0)
        bar.setColumnStretch(0, 1)
        if copy_path:
            button = QPushButton()
            button.setIcon(icon("copy"))
            button.setToolTip(tr("Copy full path"))
            button.setAccessibleName(button.toolTip())
            button.clicked.connect(self._copy_path)
            self.pick_cover = QPushButton(tr("Cover…"))
            self.pick_cover.setToolTip(tr("Choose artwork for this library"))
            self.pick_cover.clicked.connect(self.choose_cover)
            bar.addWidget(self.pick_cover, 0, 1)
            bar.addWidget(button, 0, 2)
        self._add(header)
        body = QWidget()
        body.setObjectName("infoSection")
        body.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        grid = QGridLayout(body)
        grid.setContentsMargins(9, 7, 9, 9)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(5)
        grid.setColumnStretch(0, 2)
        grid.setColumnStretch(1, 3)
        self._add(body)

        def expand(opened):
            (self.collapsed.discard if opened else self.collapsed.add)(title)
            toggle.setAccessibleDescription(tr("Expanded") if opened else tr("Collapsed"))
            motion.disclosure(toggle, body, opened, size=True)

        toggle.toggled.connect(expand)
        expand(toggle.isChecked())
        self._sections[title] = (header, toggle, body, grid)
        return grid

    def _copy_path(self):
        if self.path:
            QApplication.clipboard().setText(self.path)

    def _reader(self, name, text, lines=12):
        if name in self._readers:
            view = self._readers[name]
            view.setPlainText(text)
            view.show()
            return view
        view = DetailReader(self._inner, lines)
        view.ensurePolished()
        view.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        view.setAccessibleName(name)
        view.setReadOnly(True)
        view.setTabChangesFocus(True)
        view.installEventFilter(self)
        view.setWordWrapMode(
            QTextOption.WrapAnywhere if name == tr("Full path") else QTextOption.WrapAtWordBoundaryOrAnywhere
        )
        view.setPlainText(text)
        self._readers[name] = view
        return view

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Space and not event.modifiers():
            if isinstance(obj, QPlainTextEdit) and obj.isReadOnly() and hasattr(self.window(), "spaceShortcut"):
                if not event.isAutoRepeat():
                    self.window().spaceShortcut.activated.emit()
                return True
        if event.type() == QEvent.FontChange and isinstance(obj, DetailReader):
            obj.fit_height()
        return super().eventFilter(obj, event)

    def _rows(self, grid, pairs, start=1):
        # QGridLayout remembers its historical row count after takeAt().
        i = start
        for label, value in pairs:
            if value is None or not str(value).strip():
                continue
            grid.addWidget(self._label(label, True), i, 0, Qt.AlignTop)
            if self.fontMetrics().horizontalAdvance(str(value)) > 125 or "\n" in str(value):
                grid.addWidget(self._reader(label, str(value)), i + 1, 0, 1, 2)
                i += 1
            else:
                field = self._label(value)
                if label in (tr("Duration"), tr("Rate"), "RMS", tr("Mono RMS"), tr("Peak"), tr("Mono peak")):
                    theme.audio_readout(field)
                grid.addWidget(field, i, 1, Qt.AlignTop)
            i += 1
        return i

    def cover_key(self, path, library):
        if library:
            return library
        window = self.window()
        table = getattr(window, "tbl", None)
        if table is not None:
            model = table.model()
            row = table.currentRow()
            source = None
            if 0 <= row < len(model.rows) and os.path.normpath(str(model.rows[row].get("path", ""))) == os.path.normpath(path):
                source = model.source_for_row(model.rows[row])
            if model.source_names and (database := model.source_names.get(source or model.source_for(path))):
                return database
        return getattr(window, "_lib_name", "") or os.path.dirname(path)

    def cover_path(self, path, library):
        if self._covers:
            return self._covers.get(self.cover_key(path, library))
        return None

    def choose_cover(self):
        key = self._cover_key
        path, _ = QFileDialog.getOpenFileName(self, tr("Library cover"), "", tr("Images (*.jpg *.jpeg *.png *.webp)"))
        if not path or key != self._cover_key:
            return
        image = QPixmap(path)
        if not image.isNull():
            self._covers[key] = path
            self._custom_cover = image.scaled(152, 152, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.set_artwork(None)
            self.coverChanged.emit(path, self._custom_cover.toImage())

    def set_artwork(self, data):
        if not self.path:
            return
        image = self._custom_cover
        if not image or image.isNull():
            image = QPixmap()
            if not data or not image.loadFromData(data):
                self.cover.hide()
                return
            image = image.scaled(152, 152, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.cover.setIcon(QIcon(image))
        self.cover.setIconSize(image.size())
        self.cover.setFixedHeight(image.height())
        self.cover.show()

    def _file_section(self, size):
        grid = self._section(tr("File"), copy_path=True)
        filename = ElidedLabel()
        filename.setObjectName("product")
        filename.setText(os.path.basename(self.path))
        grid.addWidget(filename, 0, 0, 1, 2)
        path = self._reader(tr("Full path"), self.path, 0)
        if self.fontMetrics().horizontalAdvance(self.path) > 4 * max(160, self.width() - 50):
            toggle = QPushButton(tr("Show full path"))
            toggle.setCheckable(True)
            toggle.setToolTip(self.path)
            toggle.toggled.connect(path.setVisible)
            toggle.toggled.connect(lambda opened: toggle.setText(tr("Hide full path") if opened else tr("Show full path")))
            path.hide()
            grid.addWidget(toggle, 1, 0, 1, 2)
            grid.addWidget(path, 2, 0, 1, 2)
        else:
            grid.addWidget(path, 1, 0, 1, 2)
        size_text = f"{size / 1048576:.2f} MB" if size >= 1048576 else f"{size / 1024:.1f} KB"
        self._rows(grid, [(tr("Size"), size_text)], start=3)

    def show_file(self, preview, data):
        self._message.hide()
        self.scroll.verticalScrollBar().setValue(0)
        self.path = preview.path
        self.database = getattr(preview, "database", None)
        if hasattr(self, "personal"):
            header, toggle, body, _ = self._sections[tr("Personal")]
            header.show()
            motion.disclosure(toggle, body, toggle.isChecked(), animate=False, size=True)
            self.personal.refresh()
        row = dict(preview.row or {})
        key = self.cover_key(self.path, row.get("library"))
        if key != self._cover_key:
            self._cover_key = key
            self._custom_cover = None
            if path := self._covers.get(key):
                self._custom_cover = QPixmap(path).scaled(152, 152, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.set_artwork(data)
        info = preview.info
        channels = {1: tr("Mono"), 2: tr("Stereo")}.get(info.channels, f"{info.channels} ch")
        self._rows(
            self._section(tr("Audio")),
            [
                (tr("Duration"), f"{info.duration:.3f} s"),
                (tr("Rate"), f"{info.samplerate} Hz"),
                (tr("Channels"), channels),
                (tr("Format"), info.subtype),
            ],
        )
        grid = self._section(tr("Metadata"))
        if row.get("descr"):
            grid.addWidget(self._reader(tr("Description"), row["descr"]), 0, 0, 1, 2)
        next_row = self._rows(grid, [(tr(title), row.get(key)) for key, title in METADATA_FIELDS
                                    if key not in ("descr", "keywords")])
        try:
            raw = json.loads(row.get("metadata_json") or "{}")
        except (ValueError, TypeError):
            raw = {}
        keywords = row.get("keywords")
        if not keywords and isinstance(raw, dict):
            keywords = next((v for k, v in raw.items() if k.casefold() in ("keywords", "txxx:keywords")), "")
        if keywords:
            grid.addWidget(self._label(tr("Keywords"), True), next_row, 0, 1, 2)
            grid.addWidget(self._reader(tr("Keywords"), str(keywords)), next_row + 1, 0, 1, 2)
        if not grid.count():
            grid.addWidget(self._label(tr("No metadata"), True), 0, 0, 1, 2)
        grid = self._section(tr("Analysis"))
        state = row.get("analysis_state")
        if state == "ready":
            pairs = []
            multichannel = info.channels > 1
            for key, title, unit in (
                ("loudness_rms", tr("Mono RMS") if multichannel else "RMS", " dBFS"),
                ("loudness_peak", tr("Mono peak") if multichannel else tr("Peak"), " dBFS"),
                ("brightness", tr("Brightness"), "%"),
                ("harmonicity", tr("Harmonicity"), "%"),
                ("noisiness", tr("Noisiness"), "%"),
            ):
                v = row.get(key)
                if isinstance(v, (float, int)) and v > (-1 if unit == "%" else -900):
                    pairs.append((title, f"{v:.1f}{unit}"))
            self._rows(grid, pairs)
        if not grid.count():
            message = {"failed": tr("Analysis failed"), "unreadable": tr("Cannot read audio"), "running": tr("Analyzing…"), "ready": tr("No measurements")}.get(
                state, tr("Awaiting analysis")
            )
            grid.addWidget(self._label(message, True), 0, 0, 1, 2)
            if state in ("failed", "unreadable") and row.get("analysis_error"):
                grid.addWidget(self._reader(tr("Analysis error"), row["analysis_error"], 3), 1, 0, 1, 2)
        self._file_section(preview.size)
        grid = self._section(tr("Raw Metadata"))
        try:
            tags = json.loads(row.get("metadata_json") or "{}")
            raw = (
                "\n".join(f"{k}    {v}" for k, v in sorted(tags.items()) if not str(v).startswith("[binary"))
                if isinstance(tags, dict)
                else ""
            )
        except (TypeError, ValueError):
            raw = tr("Cannot read stored tags")
        grid.addWidget(self._reader(tr("Raw metadata"), raw, 8) if raw else self._label(tr("No raw tags"), True), 0, 0, 1, 2)
