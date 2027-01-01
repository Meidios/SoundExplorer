"""Workspace-only file annotations and search filters."""

import re
from collections import Counter

from PySide6.QtCore import QRect, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from soundexplorer_core.search_language import COLORS, FIELD_TOKEN, PERSONAL_FIELDS, personal_tokens
from soundexplorer_core.storage import normalize_path

from . import motion, theme
from .chrome import button
from .i18n import tr
from .icons import icon, renderer
from .results import COL_COLOR, COL_FILENAME, COL_RATING, PERSONAL_COLUMNS

SWATCHES = dict(zip(COLORS.values(), ("#e76565", "#f1964f", "#dfb540", "#56b486", "#569ce0", "#a586dd")))


def split_tags(text):
    return list(dict.fromkeys(part.strip() for part in re.split("[,;，；|]", text) if part.strip()))


def tag_query(tag):
    return f'#"{tag}"' if " " in tag else "#" + tag


def terms(text):
    tokens = list(personal_tokens(text))
    for match in FIELD_TOKEN.finditer(text):
        negative, key, value = match.groups()
        if key and key.lower() in PERSONAL_FIELDS:
            tokens.append((match.span(), bool(negative), key.lower(), value.strip('"')))
    return sorted(tokens)


def color_icon(value):
    pixmap = QPixmap(20, 20)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    renderer("swatch_fill" if value else "swatch", SWATCHES.get(value, theme.colors.muted)).render(
        painter, QRectF(0, 0, 20, 20)
    )
    painter.end()
    return QIcon(pixmap)


def star_boxes(rect):
    size = min(19, rect.height() - 2, (rect.width() - 4) // 5)
    if size <= 0:
        return
    x = rect.x() + (rect.width() - size * 5) // 2
    for i in range(5):
        yield i + 1, QRect(x + i * size, rect.center().y() - size // 2, size, size)


def tag_boxes(rect, text, metrics):
    x = rect.left() + 5
    for tag in split_tags(text):
        width = min(rect.right() - x - 4, metrics.horizontalAdvance(tag) + 14)
        if width < 16:
            break
        yield tag, QRect(x, rect.top() + 3, width, rect.height() - 6)
        x += width + 4


def paint_personal(painter, option, index, *, inverted=False):
    value = index.data(Qt.UserRole)
    rect = option.rect
    if index.column() == COL_RATING:
        for i, area in star_boxes(rect):
            filled = i <= value
            color = theme.highlight if filled else theme.colors.disabled
            if theme.signal:
                color = theme.SIGNAL_INK if inverted else theme.colors.muted if filled else theme.colors.disabled
            renderer("star_fill" if filled else "star", color).render(
                painter, QRectF(area.adjusted(1, 1, -1, -1))
            )
    elif index.column() == COL_COLOR:
        square = QRect(0, 0, 17, 17)
        square.moveCenter(rect.center())
        outline = theme.SIGNAL_INK if inverted else theme.colors.disabled
        renderer("swatch_fill" if value else "swatch", SWATCHES.get(value, outline)).render(
            painter, QRectF(square)
        )
    else:
        painter.setFont(option.font)
        for tag, area in tag_boxes(rect, value, option.fontMetrics):
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(theme.colors.field if theme.signal else theme.colors.control))
            if theme.signal:
                painter.drawRect(area)
            else:
                painter.drawRoundedRect(area, 4, 4)
            painter.setPen(QColor(theme.colors.ink))
            painter.drawText(area, Qt.AlignCenter, option.fontMetrics.elidedText(tag, Qt.ElideRight, area.width() - 8))


class Stars(QWidget):
    def __init__(self, on_change):
        super().__init__()
        self.rating = 0
        layout = QHBoxLayout(self)
        layout.setSpacing(0)
        layout.setContentsMargins(0, 0, 0, 0)
        self.stars = []
        for i in range(1, 6):
            control = QPushButton()
            control.setFlat(True)
            control.setToolTip(tr("{0} stars · Click again to clear", i))
            control.setAccessibleName(tr("{0} stars", i))
            control.setFixedSize(23, 26)
            control.setIconSize(QSize(18, 18))
            control.clicked.connect(lambda checked=False, n=i: on_change(0 if n == self.rating else n))
            layout.addWidget(control)
            self.stars.append(control)
        self.update_value(0)

    def update_value(self, rating):
        self.rating = rating
        for i, control in enumerate(self.stars, 1):
            control.setIcon(icon("star_fill" if i <= rating else "star"))


class TagEdit(QLineEdit):
    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.deleteLater()
            event.accept()
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event):
        self.deleteLater()
        super().focusOutEvent(event)


class PersonalInfo(QWidget):
    def __init__(self, w):
        super().__init__()
        self.w = w
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setHorizontalSpacing(8)
        layout.setVerticalSpacing(5)
        layout.setColumnStretch(1, 1)
        for index, title in enumerate((tr("Rating"), tr("Color"), tr("Tags"))):
            label = QLabel(title)
            label.setObjectName("secondary")
            layout.addWidget(label, index, 0)
        self.stars = Stars(lambda n: self.apply([self.path], rating=n))
        layout.addWidget(self.stars, 0, 1, Qt.AlignLeft)
        self.color = QPushButton()
        self.color.setFixedSize(30, 27)
        self.color.setFlat(True)
        self.color.setAccessibleName(tr("Set file color"))
        self.color.clicked.connect(
            lambda: self.pick_color([self.path], self.color.mapToGlobal(self.color.rect().bottomLeft()))
        )
        layout.addWidget(self.color, 1, 1, Qt.AlignLeft)
        self.tags = QLineEdit()
        self.tags.setAccessibleName(tr("Personal tags"))
        self.tags.setPlaceholderText(tr("Add tags…"))
        self.tags.setToolTip(tr("Separate tags with commas · Enter to save"))
        self.tags.returnPressed.connect(self.enter_tags)
        layout.addWidget(self.tags, 2, 1)
        self.path = None
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.filter_tag)
        w.tbl.personalClick.connect(self.cell)
        self.hide()

    def enter_tags(self):
        self.apply([self.path], tags=self.tags.text().strip())
        self.w._focus_results()

    def refresh(self):
        path = self.w.infoPanel.path
        self.setVisible(bool(path))
        if path:
            rating, color, tags, _ = self.w.tbl.model().note(path)
            self.stars.update_value(rating)
            self.color.setIcon(color_icon(color))
            self.color.setToolTip(tr(color) if color else tr("Choose a color"))
            if path != self.path or not self.tags.hasFocus() or not self.tags.isModified():
                self.tags.setText(tags)
        self.path = path

    def apply(self, paths, **fields):
        if not paths or not paths[0]:
            return
        w = self.w
        w.studio.annotate(paths, **fields)
        model = w.tbl.model()
        for path in paths:
            rating, color, tags, hidden = model.note(path)
            model.notes[normalize_path(path)] = (
                fields.get("rating", rating),
                fields.get("color", color),
                fields.get("tags", tags),
                hidden,
            )
        self.refresh()
        w.tbl.viewport().update()
        # Editing a star in an unfiltered million-file view needs only a repaint.
        sort = w.tbl.horizontalHeader().sortIndicatorSection()
        if (
            w._search._busy
            or sort in PERSONAL_COLUMNS
            or terms(w.inp.text())
            or ("tags" in fields and (w.inp.text().strip() or w._filters.exclude))
        ):
            w._refresh()

    def pick_color(self, paths, point):
        menu = QMenu(self.w)
        for name in (*SWATCHES, ""):
            menu.addAction(
                color_icon(name), tr(name) if name else tr("Clear color"), lambda checked=False, c=name: self.apply(paths, color=c)
            )
        menu.exec(point)
        menu.deleteLater()

    def cell(self, index, point, edit):
        self.timer.stop()
        table = self.w.tbl
        path = index.siblingAtColumn(COL_FILENAME).data(Qt.UserRole)
        paths = table.get_selected_paths()
        if path not in paths:
            paths = [path]
        rect = table.visualRect(index)
        value = index.data(Qt.UserRole)
        if index.column() == COL_RATING:
            for i, box in star_boxes(rect):
                if box.left() <= point.x() <= box.right():
                    rating = 0 if i == value and len(paths) == 1 else i
                    self.apply(paths, rating=rating)
                    break
        elif index.column() == COL_COLOR:
            self.pick_color(paths, table.viewport().mapToGlobal(point))
        elif edit:
            editor = TagEdit(table.viewport())
            editor.setGeometry(rect)
            editor.setText(value if len(paths) == 1 else "")
            editor.setPlaceholderText(tr("Replace tags on {0} files", len(paths)))
            editor.setAccessibleName(tr("Edit personal tags"))
            editor.returnPressed.connect(lambda: self.commit(editor, paths))
            editor.show()
            editor.setFocus()
            editor.selectAll()
        else:
            for tag, box in tag_boxes(rect, value, table.fontMetrics()):
                if box.contains(point):
                    self.pending_tag = tag
                    self.timer.start(QApplication.doubleClickInterval() + 20)

    def commit(self, editor, paths):
        self.apply(paths, tags=editor.text().strip())
        self.w._focus_results()
        editor.deleteLater()

    def filter_tag(self):
        self.w.personalFilters.change("personal", self.pending_tag, True)


class PersonalFilters(QWidget):
    def __init__(self, w):
        super().__init__()
        self.w = w
        self.button = button("star", tr("Personal filters"))
        self.button.setToolTip(tr("Filter by personal tags, rating and color"))
        self.button.clicked.connect(self.open)
        self.popup = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.scroller = QScrollArea()
        self.scroller.setFrameShape(QFrame.NoFrame)
        self.scroller.setWidgetResizable(True)
        self.scroller.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroller.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        layout.addWidget(self.scroller, 1)
        self.chips = QHBoxLayout()
        self.chips.setContentsMargins(0, 0, 0, 0)
        contents = QWidget()
        contents.setLayout(self.chips)
        self.scroller.setWidget(contents)
        self.clear = QPushButton(tr("Clear all"))
        self.clear.setToolTip(tr("Clear personal filters"))
        self.clear.clicked.connect(lambda: self.change(None))
        layout.addWidget(self.clear)
        self.previous = None
        self.hide()

    def change(self, key, value="", enabled=False, *, remove=None):
        text = self.w.inp.text()
        for span, neg, field, old in reversed(terms(text)):
            if remove is not None:
                match = span == remove
            else:
                match = key is None or (
                    field == key and not neg and (key == "rating" or old.casefold() == value.casefold())
                )
            if match:
                a, b = span
                text = (text[:a].rstrip() + " " + text[b:].lstrip()).strip()
        if enabled:
            if key == "rating":
                suffix = {">=": "+", "<=": "-", "": ""}[value[:-1]]
                token = value[-1] + "*" + suffix
            else:
                token = tag_query(value) if key == "personal" else "@" + value
            text = (text.strip() + " " + token).strip()
        self.w.inp.setText(text)
        self.w._refresh(commit=bool(text))
        self.refresh()

    def refresh(self):
        items = terms(self.w.inp.text())
        if items == self.previous:
            return
        previous = {tuple(term[1:]) for term in self.previous or ()}
        current = {tuple(term[1:]) for term in items}
        if previous - current:
            motion.depart(self)
        else:
            motion.clear_departure(self)
        self.previous = items
        while self.chips.count():
            widget = self.chips.takeAt(0).widget()
            if widget:
                widget.hide()
                widget.deleteLater()
        self.setVisible(bool(items))
        for span, neg, key, value in items:
            label = {"rating": value + " stars", "personal": "#" + value, "color": value}[key]
            chip = QPushButton(icon("x_mark"), (tr("Exclude ") if neg else "") + label.replace("&", "&&"))
            chip.clicked.connect(lambda checked=False, pos=span: self.change("", remove=pos))
            self.chips.addWidget(chip)
            if (neg, key, value) not in previous and self.isVisible():
                chip.show()
                motion.emphasize(chip, motion.MENU_MS)
        self.chips.addStretch()
        self.scroller.setFixedHeight(self.clear.sizeHint().height() + 12)

    def counts(self):
        return Counter(tag for _, _, tags, _ in self.w.tbl.model().notes.values() for tag in split_tags(tags))

    def suggest(self, prefix, token):
        inp = self.w.inp
        if token != inp._token or not inp.hasFocus() or inp.composing:
            return
        options = []
        if prefix.startswith("#"):
            for name, count in self.counts().most_common():
                if name.casefold().startswith(prefix[1:].casefold()):
                    options.append((tag_query(name), str(count)))
        else:
            options = [
                ("@" + name, "") for name in (*SWATCHES, *COLORS) if name.casefold().startswith(prefix[1:].casefold())
            ]
        inp._pending_matches = False
        inp._popup.show_suggestions(inp.text(), [inp._head + word for word, _ in options])
        for i, (_, count) in enumerate(options[:10]):
            inp._popup.item(i).setData(Qt.UserRole + 2, count)

    def open(self):
        self.popup = panel = FilterPopup(self)
        anchor = self.button.mapToGlobal(self.button.rect().bottomLeft())
        screen = self.button.screen().availableGeometry()
        panel.adjustSize()
        panel.move(
            max(screen.left(), min(anchor.x(), screen.right() - panel.width())),
            max(screen.top(), min(anchor.y(), screen.bottom() - panel.height())),
        )
        panel.show()


class FilterPopup(QFrame):
    def __init__(self, owner):
        super().__init__(owner.w, Qt.Popup)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setObjectName("sidebarSection")
        self.setFixedWidth(max(296, self.fontMetrics().horizontalAdvance(tr("At least")) + 214))
        self.owner = owner
        values = [(k, v) for _, neg, k, v in terms(owner.w.inp.text()) if not neg]
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("Rating")))
        row = QHBoxLayout()
        self.stars = Stars(self.set_rating)
        row.addWidget(self.stars)
        self.mode = QComboBox()
        for title, op in ((tr("At least"), ">="), (tr("Exactly"), ""), (tr("At most"), "<=")):
            self.mode.addItem(title, op)
        rating = next((v for k, v in values if k == "rating"), "")
        if re.fullmatch(r"(>=|<=|=)?[0-5]", rating):
            self.stars.update_value(int(rating[-1]))
            self.mode.setCurrentIndex(self.mode.findData(rating[:-1] if rating[:-1] != "=" else ""))
        self.mode.currentIndexChanged.connect(lambda: self.set_rating(self.stars.rating) if self.stars.rating else None)
        row.addWidget(self.mode)
        layout.addLayout(row)
        layout.addWidget(QLabel(tr("Color")))
        palette = QHBoxLayout()
        for name in SWATCHES:
            control = QPushButton(color_icon(name), "")
            control.setCheckable(True)
            control.setFixedSize(33, 31)
            control.setAccessibleName(tr(name))
            control.setToolTip(tr(name))
            control.setChecked(any(k == "color" and v.casefold() == name.casefold() for k, v in values))
            control.clicked.connect(lambda checked, c=name: owner.change("color", c, checked))
            palette.addWidget(control)
        layout.addLayout(palette)
        layout.addWidget(QLabel(tr("Personal tags")))
        self.find = QLineEdit()
        self.find.setPlaceholderText(tr("Search tags…"))
        self.find.setClearButtonEnabled(True)
        layout.addWidget(self.find)
        self.tags = QListWidget()
        self.tags.setMaximumHeight(180)
        selected = {v.casefold() for k, v in values if k == "personal"}
        for name, count in owner.counts().most_common():
            item = QListWidgetItem(f"{name}    ·    {count:,}", self.tags)
            item.setData(Qt.UserRole, name)
            item.setCheckState(Qt.Checked if name.casefold() in selected else Qt.Unchecked)
        self.tags.itemPressed.connect(self.remember_tag)
        self.tags.itemClicked.connect(self.toggle_tag)
        self.tags.itemChanged.connect(
            lambda item: owner.change("personal", item.data(Qt.UserRole), item.checkState() == Qt.Checked)
        )
        self.find.textChanged.connect(self.filter_items)
        layout.addWidget(self.tags)
        buttons = QHBoxLayout()
        clear = QPushButton(tr("Clear filters"))
        clear.clicked.connect(lambda: owner.change(None))
        clear.clicked.connect(self.close)
        buttons.addWidget(clear)
        done = QPushButton(tr("Done"))
        done.clicked.connect(self.close)
        buttons.addWidget(done)
        layout.addLayout(buttons)

    def remember_tag(self, item):
        self._pressed = item.checkState()

    def toggle_tag(self, item):
        # Clicking the checkbox already changed its state, clicking the text did not.
        if item.checkState() == getattr(self, "_pressed", None):
            item.setCheckState(Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked)

    def filter_items(self, text):
        for i in range(self.tags.count()):
            item = self.tags.item(i)
            item.setHidden(text.casefold() not in item.data(Qt.UserRole).casefold())

    def set_rating(self, n):
        self.stars.update_value(n)
        self.owner.change("rating", self.mode.currentData() + str(n), bool(n))
