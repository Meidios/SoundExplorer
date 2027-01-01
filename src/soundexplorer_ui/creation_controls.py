"""Shared controls for keyword creation and variations of the current source stack."""
from PySide6.QtCore import QEvent, QRectF, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from soundexplorer_core.creation import PARAMS, PITCH_MODES

from . import theme
from .chrome import SegmentSwitch, describe
from .controls import AccentCheckBox
from .creation_timeline import LANES
from .delivery import combo
from .i18n import tr
from .icons import icon, renderer
from .search_help import add_search_help
from .studio_controls import action, numeric


def line(*widgets):
    layout = QHBoxLayout()
    layout.setSpacing(theme.GAP)
    for widget in widgets:
        if widget is None:
            layout.addStretch()
        else:
            layout.addWidget(QLabel(widget) if isinstance(widget, str) else widget)
    return layout


def number(low, high, value, suffix="", digits=0):
    field = numeric(low, high, digits, suffix)
    field.setValue(value)
    field.setSingleStep(.1 if digits else 1)
    width = max(field.fontMetrics().horizontalAdvance(field.textFromValue(v) + suffix) for v in (low, high))
    field.setMinimumWidth(width + 54)
    return field


def parameter(label, field):
    cell = QWidget()
    layout = QVBoxLayout(cell)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(1)
    cell.setObjectName("creationParameter")
    title = QLabel(label)
    title.setObjectName("secondary")
    # Use typographic line spacing for the three compact rows so CJK fallback
    # metrics don't push the Generate button below the 640 px viewport.
    font = title.font()
    font.setStyleStrategy(font.styleStrategy() | QFont.StyleStrategy.PreferTypoLineMetrics)
    title.setFont(font)
    title.setBuddy(field)
    field.setAccessibleName(label)
    layout.addWidget(title)
    layout.addWidget(field)
    return cell


def heading(label):
    title = QLabel(label)
    title.setObjectName("supportHeading")
    return title


def divider():
    rule = QFrame()
    rule.setObjectName("supportDivider")
    rule.setFixedHeight(1)
    return rule


class _Switch(QStyledItemDelegate):
    """Use the same accent and tick as the other controls across themes."""
    def paint(self, painter, option, index):
        self.initStyleOption(option, index)
        style = option.widget.style()
        rect = style.subElementRect(QStyle.SE_ItemViewItemCheckIndicator, option, option.widget)
        rect.moveCenter(option.rect.center())
        checked = index.data(Qt.CheckStateRole) == Qt.Checked.value
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen if checked else QPen(QColor(theme.colors.control)))
        painter.setBrush(QColor(theme.highlight if checked else theme.colors.field))
        radius = 0 if theme.signal else 3
        painter.drawRoundedRect(rect, radius, radius)
        if checked:
            renderer("tick", theme.colors.background).render(painter, QRectF(rect))
        painter.restore()

    def editorEvent(self, event, model, option, index):
        if event.type() == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            value = Qt.Unchecked if index.data(Qt.CheckStateRole) else Qt.Checked
            return model.setData(index, value.value, Qt.CheckStateRole)
        return False


RANGES = {
    "offset": (2000, 15, " ms"), "pitch": (24, 3, " st"), "gain": (24, 3, " dB"),
    "pan": (100, 15, " %"), "tone": (18, 2, " dB"),
}


class _LibraryMenu(QMenu):
    """Apply each library choice without dismissing the menu."""

    @staticmethod
    def _toggle(item):
        if item is None or not item.isEnabled() or not item.isCheckable():
            return False
        item.toggle()
        return True

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._toggle(self.actionAt(event.position().toPoint())):
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter) and self._toggle(self.activeAction()):
            event.accept()
            return
        super().keyPressEvent(event)


class Parameters(QFrame):
    changed = Signal()
    generate = Signal()
    switch = Signal()

    def __init__(self, w):
        super().__init__()
        self.w = w
        self.setObjectName("sidebarSection")
        self.variation = False
        self.pending = 0
        self.edit_source = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*([theme.INSET] * 4))
        layout.setSpacing(theme.GAP)
        self.search_mode = action(tr("Create"), self.change_mode)
        self.variation_mode = action(tr("Variation"), self.change_mode)
        self.mode_switch = SegmentSwitch(((self.search_mode, "create"), (self.variation_mode, "dice")))
        layout.addWidget(self.mode_switch)
        self.query_panel = QWidget()
        query = QVBoxLayout(self.query_panel)
        query.setContentsMargins(0, 1, 0, 0)
        query.setSpacing(theme.GAP)
        self.query = QLineEdit()
        self.query.setClearButtonEnabled(True)
        add_search_help(self.query)
        self.query.setPlaceholderText(tr("Search sounds · Enter to create"))
        self.query.returnPressed.connect(self.generate)
        query.addWidget(self.query)
        self.scope = QPushButton()
        self.menu = _LibraryMenu(self.scope)
        self.scope.setMenu(self.menu)
        self.scope.setMinimumWidth(112)
        self.advanced = QPushButton(icon("filters"), tr("Advanced search"))
        self.advanced.setCheckable(True)
        self.advanced.setToolTip(tr("Set different keywords for each item. Blank rows use the main search."))
        scope_row = line(self.scope, self.advanced)
        scope_row.setStretch(0, 1)
        query.addLayout(scope_row)
        self.item_panel = QWidget()
        fields = QGridLayout(self.item_panel)
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setVerticalSpacing(4)
        self.item_fields = []
        for row in range(8):
            title = QLabel(tr("Item {0}", row + 1))
            title.setObjectName("secondary")
            field = QLineEdit()
            field.setAccessibleName(title.text())
            field.setClearButtonEnabled(True)
            field.setPlaceholderText(tr("Use main search"))
            field.returnPressed.connect(self.generate)
            title.setBuddy(field)
            fields.addWidget(title, row, 0)
            fields.addWidget(field, row, 1)
            self.item_fields.append(field)
        query.addWidget(self.item_panel)
        self.item_panel.hide()
        self.advanced.toggled.connect(self.item_panel.setVisible)
        self.random = AccentCheckBox(tr("Random sources"))
        self.random.setChecked(True)
        self.trim = AccentCheckBox(tr("Trim"))
        self.trim.setChecked(True)
        self.normalize = AccentCheckBox(tr("Normalize"))
        self.normalize.setToolTip(tr("Adjust each mix to a peak of −1 dBFS"))
        self.transient_sync = AccentCheckBox(tr("Transient Sync"))
        self.transient_sync.setChecked(True)
        self.transient_sync.setToolTip(tr("Align attacks with the energy peaks of swells. Random offset is paused."))
        query.addLayout(line(self.random, None, self.trim, None, self.normalize))
        query.addWidget(divider())
        layout.addWidget(self.query_panel)

        self.presets = QComboBox()
        self.presets.addItem(tr("Custom settings"))
        self.presets.addItems(list(self.saved()))
        self.presets.activated.connect(self.load_preset)
        self.presets.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.presets.setMinimumContentsLength(8)
        self.presets.setMinimumWidth(135)
        preset_row = line(self.presets, action(tr("Save preset…"), self.save_preset))
        preset_row.setStretch(0, 1)
        layout.addLayout(preset_row)

        self.count = number(1, 128, 4)
        self.items = number(2, 8, 5)
        self.items.valueChanged.connect(self.sync_item_fields)
        self.sync_item_fields()
        self.length = number(.01, 120, 2, " s", 2)
        self.reverse = number(0, 100, 0, " %")
        self.trim.toggled.connect(self.length.setEnabled)
        self.strength = number(0, 100, 100, " %")
        self.pitch_mode = combo(PITCH_MODES)
        items = parameter(tr("Items"), self.items)
        length = parameter(tr("Length"), self.length)
        reverse = parameter(tr("Reverse chance"), self.reverse)
        self.create_fields = (items, length, reverse)
        parameters = QVBoxLayout()
        parameters.setSpacing(4)
        for left, right in (
            (parameter(tr("Groups"), self.count), items),
            (length, reverse),
            (parameter(tr("Strength"), self.strength), parameter(tr("Pitch mode"), self.pitch_mode)),
        ):
            row = QHBoxLayout()
            row.setSpacing(theme.INSET)
            row.addWidget(left, 1)
            row.addWidget(right, 1)
            parameters.addLayout(row)
        layout.addLayout(parameters)
        layout.addWidget(divider())
        grid = self.range_grid = QGridLayout()
        grid.setHorizontalSpacing(theme.GAP)
        grid.setVerticalSpacing(4)
        grid.addWidget(heading(tr("Variation range")), 0, 0, 1, 2)
        grid.addWidget(heading(tr("Points")), 0, 2)
        self.ranges = {}
        for row, (key, (limit, value, unit)) in enumerate(RANGES.items(), 1):
            label = tr("Offset") if key == "offset" else tr(LANES[key][0])
            field = number(0, limit, value, unit, 1 if key in ("gain", "pitch", "tone") else 0)
            describe(field, tr("Random range for {0}", label))
            points = number(1, 32, 1)
            points.setSpecialValueText(tr("Fixed"))
            describe(points, tr("Fixed value or number of envelope points · {0}", label))
            self.ranges[key] = field, points
            title = QLabel(label)
            mark = QFrame()
            mark.setFixedSize(4, 14)
            mark.setObjectName("laneColor")
            if key in LANES:
                mark.setStyleSheet(f"background-color:{LANES[key][1]};")
            grid.addLayout(line(mark, title), row, 0)
            grid.addWidget(field, row, 1)
            if key != "offset":
                grid.addWidget(points, row, 2)
                points.setFixedWidth(points.fontMetrics().horizontalAdvance(tr("Fixed")) + 54)
            else:
                grid.addWidget(self.transient_sync, row, 2)
                points.setParent(self)
                points.hide()
            field.valueChanged.connect(self.edited)
            points.valueChanged.connect(self.edited)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)
        self.matrix_title = heading(tr("Randomize by layer"))
        self.matrix_divider = divider()
        layout.addWidget(self.matrix_divider)
        layout.addWidget(self.matrix_title)
        self.matrix = QTableWidget(0, len(PARAMS))
        self.matrix.setAccessibleName(tr("Randomize by layer"))
        self.matrix.setHorizontalHeaderLabels([tr("Pitch"), tr("Time"), tr("Volume"), tr("Pan"), tr("Tone")])
        self.matrix.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.matrix.verticalHeader().setDefaultSectionSize(theme.ROW)
        self.matrix.setShowGrid(False)
        self.matrix.setSelectionMode(QTableWidget.NoSelection)
        self.matrix.setFocusPolicy(Qt.NoFocus)
        self.matrix.setItemDelegate(_Switch(self.matrix))
        self.matrix.setEditTriggers(QTableWidget.NoEditTriggers)
        self.matrix.itemChanged.connect(self.edited)
        layout.addWidget(self.matrix)
        self.generate_button = action(tr("Generate"), self.generate.emit)
        self.generate_button.setObjectName("addClip")
        self.generate_button.setProperty("generateAction", True)
        layout.addWidget(self.generate_button)
        layout.addStretch()
        for field in (self.strength, self.count, self.items, self.length, self.reverse):
            field.valueChanged.connect(self.edited)
        self.transient_sync.toggled.connect(self.update_offset)
        for checkbox in (self.random, self.trim, self.normalize, self.transient_sync):
            checkbox.toggled.connect(self.edited)
        self.pitch_mode.currentIndexChanged.connect(self.edited)
        self.set_mode(False)

    def set_compact(self, compact):
        self.layout().setSpacing(5 if compact else 12)
        self.query_panel.layout().setSpacing(4 if compact else theme.GAP)
        self.range_grid.setVerticalSpacing(2 if compact else theme.GAP)

    def change_mode(self):
        if self.variation_mode.isChecked() != self.variation:
            self.switch.emit()

    def offer_selection(self, count):
        self.pending = count if 2 <= count <= 8 else 0
        has_layers = self.variation and bool(self.matrix.rowCount())
        self.matrix.setVisible(has_layers)
        self.matrix_title.setVisible(has_layers)
        self.matrix_divider.setVisible(has_layers)
        empty = self.variation and not has_layers
        if empty:
            label = tr("Make variations ({0})", self.pending) if self.pending else tr("Make variations")
        else:
            label = tr("Roll again") if self.variation else tr("Generate")
        self.generate_button.setText(label)
        self.generate_button.setEnabled(not empty or bool(self.pending))

    def update_offset(self):
        enabled = self.variation or not self.transient_sync.isChecked()
        field = self.ranges["offset"][0]
        field.setEnabled(enabled)
        field.setToolTip(field.accessibleName() if enabled else self.transient_sync.toolTip())

    def set_mode(self, variation):
        self.variation = variation
        self.update_offset()
        (self.variation_mode if variation else self.search_mode).setChecked(True)
        self.query_panel.setVisible(not variation)
        self.transient_sync.setVisible(not variation)
        for cell in self.create_fields:
            cell.setVisible(not variation)
        self.offer_selection(self.pending)

    def bind(self, layers):
        with QSignalBlocker(self.matrix):
            self.matrix.setRowCount(len(layers))
            for row, item in enumerate(layers):
                self.matrix.setVerticalHeaderItem(row, QTableWidgetItem(f"L{row + 1}"))
                for col, key in enumerate(PARAMS):
                    cell = QTableWidgetItem()
                    cell.setToolTip(item.get("label", "") + " · " + self.matrix.horizontalHeaderItem(col).text())
                    cell.setCheckState(Qt.Unchecked if key in item.get("bypass", ()) else Qt.Checked)
                    self.matrix.setItem(row, col, cell)
            self.matrix.setFixedHeight(self.matrix.horizontalHeader().sizeHint().height() + min(5, len(layers)) * theme.ROW + 6)

    def bypass(self, row):
        return [key for col, key in enumerate(PARAMS) if self.matrix.item(row, col).checkState() != Qt.Checked]

    def edited(self):
        if not self.signalsBlocked():
            self.edit_source = self.sender()
            self.presets.setCurrentIndex(0)
            self.changed.emit()

    def reload_libraries(self):
        active = self.databases()
        names = self.w.dbmgr.list_libs()
        self.menu.clear()
        paths = list(map(str, self.w.dbmgr.library_paths()))
        if not active:
            active = tuple(map(str, self.w._databases()))
        for name, path in zip(names, paths, strict=True):
            item = self.menu.addAction(name)
            item.setData(path)
            item.setCheckable(True)
            item.setChecked(path in active)
            item.toggled.connect(self.update_scope)
        self.update_scope()

    def databases(self):
        return tuple(action.data() for action in self.menu.actions() if action.isChecked())

    def update_scope(self):
        names = [a.text() for a in self.menu.actions() if a.isChecked()]
        self.scope.setText(tr("Libraries ({0})", len(names)))
        self.scope.setToolTip("\n".join(names) or tr("Select at least one library."))

    def sync_item_fields(self):
        for row, field in enumerate(self.item_fields):
            visible = row < self.items.value()
            self.item_panel.layout().itemAtPosition(row, 0).widget().setVisible(visible)
            field.setVisible(visible)

    def item_keywords(self):
        if not self.advanced.isChecked():
            return ()
        return tuple(field.text().strip() for field in self.item_fields[:int(self.items.value())])

    def values(self, seed):
        amounts = {k: (amount.value(), int(points.value())) for k, (amount, points) in self.ranges.items()}
        return dict(seed=seed, count=int(self.count.value()), strength=self.strength.value(), amounts=amounts,
                    pitch_mode=self.pitch_mode.currentData(), items=int(self.items.value()), length=self.length.value(),
                    reverse=self.reverse.value(), trim=self.trim.isChecked(), random=self.random.isChecked(),
                    normalize=self.normalize.isChecked(), transient_sync=self.transient_sync.isChecked())

    def saved(self):
        return self.w._settings.get("creation_presets", {})

    def save_preset(self):
        name, ok = QInputDialog.getText(self, tr("Save preset"), tr("Name"))
        name = name.strip()
        if not ok or not name:
            return
        settings = self.w._settings.setdefault("creation_presets", {})
        base = name
        i = 1
        while name in settings:
            i += 1
            name = f"{base} {i}"
        settings[name] = self.values(0)
        if self.variation:
            settings[name]["bypass"] = [self.bypass(i) for i in range(self.matrix.rowCount())]
        self.presets.addItem(name)
        self.presets.setCurrentIndex(self.presets.count() - 1)

    def load_preset(self, index):
        if not index:
            return
        self.edit_source = None
        self.restore_values(self.saved()[self.presets.itemText(index)])
        self.changed.emit()

    def restore_values(self, saved):
        with QSignalBlocker(self):
            for param in ("count", "items", "strength", "length", "reverse"):
                getattr(self, param).setValue(saved[param])
            for param in ("trim", "random", "normalize"):
                getattr(self, param).setChecked(saved[param])
            self.transient_sync.setChecked(saved.get("transient_sync", True))
            self.pitch_mode.setCurrentIndex(self.pitch_mode.findData(saved["pitch_mode"]))
            for key, (field, points) in self.ranges.items():
                value, n = saved["amounts"][key]
                field.setValue(value)
                points.setValue(n)
            if self.variation:
                with QSignalBlocker(self.matrix):
                    for row, bypass in enumerate(saved.get("bypass", [])[:self.matrix.rowCount()]):
                        for col, key in enumerate(PARAMS):
                            self.matrix.item(row, col).setCheckState(Qt.Unchecked if key in bypass else Qt.Checked)
