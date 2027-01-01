"""Modal editors for a single layer. No edits are applied to the original Clip."""
from dataclasses import asdict
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QSizePolicy,
    QVBoxLayout,
)

from soundexplorer_core.layers import RULES
from soundexplorer_services.layer_mix import OUTPUTS
from soundexplorer_services.layer_pools import KINDS
from soundexplorer_services.player import Player

from . import theme
from .delivery import combo
from .equalizer import Equalizer
from .i18n import tr
from .randomizer import range_grid
from .studio_controls import action, numeric


def controls(dialog, layout, title):
    row = QHBoxLayout()
    row.addStretch()
    row.addWidget(action(tr("Cancel"), dialog.reject))
    confirm = action(title, dialog.accept)
    confirm.setDefault(True)
    row.addWidget(confirm)
    layout.addLayout(row)
    return confirm


def hint(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setObjectName("secondary")
    label.setTextFormat(Qt.PlainText)
    return label


class Picker(QDialog):
    def __init__(self, parent, title, rows):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(520, 360)
        layout = QVBoxLayout(self)
        search = QLineEdit()
        search.setPlaceholderText(tr("Filter…"))
        search.setClearButtonEnabled(True)
        layout.addWidget(search)
        self.items = QListWidget()
        for text, value in rows:
            cell = QListWidgetItem(text, self.items)
            cell.setToolTip(text)
            cell.setData(Qt.UserRole, value)
        layout.addWidget(self.items)
        self.open = controls(self, layout, tr("Open"))
        self.items.itemDoubleClicked.connect(self.accept)
        search.textChanged.connect(self.filter)
        self.filter("")

    def filter(self, text):
        first = -1
        for i in range(self.items.count()):
            item = self.items.item(i)
            match = all(word in item.text().casefold() for word in text.casefold().split())
            item.setHidden(not match)
            if first < 0 and match:
                first = i
        self.items.setCurrentRow(first)
        self.open.setEnabled(first >= 0)

    def choice(self):
        try:
            if self.exec() and self.items.currentItem():
                return self.items.currentItem().data(Qt.UserRole)
        finally:
            self.deleteLater()


class RulesDialog(QDialog):
    def __init__(self, parent, item):
        super().__init__(parent)
        self.setWindowTitle(tr("Random ranges · ") + item["label"])
        self.resize(434, 360)
        layout = QVBoxLayout(self)
        layout.setSpacing(theme.GAP)
        self.fields = range_grid(self, layout, RULES, self.changed)
        for key, (a, b, locked) in item["rules"].items():
            low, high, lock = self.fields[key]
            with QSignalBlocker(low), QSignalBlocker(high), QSignalBlocker(lock):
                low.setValue(a)
                high.setValue(b)
                lock.setChecked(locked)
            self.changed(key, 0)
        layout.addWidget(hint(tr("Ranges offset the original values. Reverse flips direction. Play chance controls "
                              "whether the layer sounds. Locks hold the current value.")))
        controls(self, layout, tr("Apply"))

    def changed(self, key, column):
        low, high, lock = self.fields[key]
        if low.value() > high.value():
            if column == 1:
                high.setValue(low.value())
            else:
                low.setValue(high.value())
        low.setEnabled(not lock.isChecked())
        high.setEnabled(not lock.isChecked())

    def values(self):
        return {key: (a.value(), b.value(), lock.isChecked()) for key, (a, b, lock) in self.fields.items()}


def edit_eq(parent, item):
    dialog = QDialog(parent)
    dialog.setWindowTitle(tr("Layer EQ · ") + item["label"])
    dialog.resize(448, 310)
    layout = QVBoxLayout(dialog)
    # The inspector writes player.processing. Never apply a layer filter to the master bus.
    target = Player(dialog)
    try:
        eq = Equalizer(target)
        eq.monitor.hide()
        eq.lock.hide()
        eq.load(item["path"], item["rate"], item["channels"])
        eq.restore_processing(item["processing"])
        layout.addWidget(eq)
        controls(dialog, layout, tr("Apply"))
        if dialog.exec():
            return asdict(target.processing)
    finally:
        target.close()
        dialog.deleteLater()


class PoolDialog(QDialog):
    def __init__(self, parent, w, item):
        super().__init__(parent)
        self.w = w
        self.saved = pool = item["pool"]
        self.setWindowTitle(tr("Layer pool · ") + item["label"])
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.kind = combo(KINDS)
        self.kind.setCurrentIndex(self.kind.findData(pool["kind"]))
        form.addRow(tr("Choose from"), self.kind)
        self.library = QComboBox()
        self.library.addItem(tr("All libraries"), "")
        for name, path in zip(w.dbmgr.list_libs(), w.dbmgr.library_paths()):
            self.library.addItem(name, str(path))
        self.library.setCurrentIndex(max(0, self.library.findData(pool.get("library", str(w.db.path)))))
        self.group = QComboBox()
        self.group.addItem(tr("All Clips"), None)
        self.group.addItem(tr("Unsorted"), "")
        for name, _ in w.studio.bins():
            self.group.addItem(name, name)
        self.group.setCurrentIndex(max(0, self.group.findData(pool.get("bin"))))
        self.collection = QComboBox()
        for key, name in w.coldb.list_collections():
            self.collection.addItem(name, key)
        if pool.get("collection") is not None:
            self.collection.setCurrentIndex(self.collection.findData(pool["collection"]))
        self.text = QLineEdit(pool["text"])
        self.rows = []
        for label, control in ((tr("Library"), self.library), (tr("Bin"), self.group), (tr("Collection"), self.collection),
                               (tr("Search"), self.text)):
            control.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            title = QLabel(label)
            self.rows.append((title, control))
            form.addRow(title, control)
        self.duration = numeric(0, 1000, 1, " %")
        self.level = numeric(0, 120, 1, " dB")
        for spin, value in ((self.duration, pool["duration"]), (self.level, pool["level"])):
            spin.setSpecialValueText(tr("Off"))
            spin.setValue(value)
        form.addRow(tr("Max duration difference"), self.duration)
        form.addRow(tr("Max RMS difference"), self.level)
        self.info = hint("")
        layout.addWidget(self.info)
        self.apply = controls(self, layout, tr("Bind pool"))
        self.kind.currentTextChanged.connect(self.refresh)
        self.library.currentIndexChanged.connect(self.refresh)
        self.text.textChanged.connect(self.refresh)
        self.collection.currentIndexChanged.connect(self.refresh)
        self.refresh()

    def refresh(self, *_):
        kind = self.kind.currentData()
        show = (kind in ("Library", "UCS", "Similar", "Contrast", "Same category", "Search"),
                kind == "Clips", kind == "Collection", kind in ("Search", "Library", "UCS", "Clips"))
        for (title, control), visible in zip(self.rows, show):
            title.setVisible(visible)
            control.setVisible(visible)
        self.rows[-1][0].setText("CatID" if kind == "UCS" else tr("Search"))
        self.text.setPlaceholderText("UCS CatID" if kind == "UCS" else tr("Optional filter"))
        request = self.w._search._request
        note = {
            "Same query": tr("Bind the current search, scope and filters. ") + (request.text if request else ""),
            "Space": tr("Bind the visible matching points from the current Space view."),
            "Same file Take": tr("Use Region settings. Loop layers use other saved loops in the same file."),
            "Similar": tr("Use the closest analyzed files to this source range."),
            "Contrast": tr("Use the most distant analyzed files from this source range."),
        }.get(kind, tr("Limits compare source duration and RMS before layer processing."))
        self.info.setText(note)
        self.apply.setEnabled(not (
            (kind == "Same query" and request is None) or (kind == "Library" and not self.library.currentData())
            or (kind == "Collection" and self.collection.currentIndex() < 0)
            or (kind == "UCS" and not self.text.text().strip())
        ))

    def values(self):
        kind = self.kind.currentData()
        pool = dict(kind=kind, duration=self.duration.value(), level=self.level.value(), text=self.text.text().strip())
        if kind == "Clips":
            pool["bin"] = self.group.currentData()
        elif kind == "Same query":
            request = self.w._search._request
            pool.update(text=request.text, folder=request.folder, filters=asdict(request.filters),
                        databases=list(map(str, request.databases)), paths=request.collection,
                    favorites=sorted(request.favorites) if request.favorites is not None else None,
                    segment=bool(request.segment), segment_deduplicate=bool(request.segment_deduplicate),
                    reference=request.reference,
                    reference_bounds=list(request.reference_bounds) if request.reference_bounds else None,
                    external_reference=bool(request.external_reference),
                    weights=dict(request.weights) if request.weights else None)
        elif kind == "Space":
            space = self.w.space
            pool["paths"] = [space.row(i)["path"] for i in space.targets] if space.targets is not None else []
            pool["databases"] = list(map(str, self.w._databases()))
        elif kind == "Collection":
            pool["collection"] = self.collection.currentData()
        elif kind != "Same file Take":
            pool["library"] = self.library.currentData()
            if pool["library"]:
                pool["databases"] = [pool["library"]]
        return pool


class LayerExport(QDialog):
    def __init__(self, parent, count, rate):
        super().__init__(parent)
        self.setWindowTitle(tr("Export layers"))
        self.setMinimumWidth(476)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.output = combo(OUTPUTS)
        self.subtype = combo(["FLOAT", "PCM_24", "PCM_16"])
        self.name = QLineEdit(parent.name.text())
        form.addRow(tr("Name"), self.name)
        form.addRow(tr("Processed WAV"), self.output)
        form.addRow(tr("Stereo · {0} Hz", rate), self.subtype)
        layout.addLayout(form)
        folder = QHBoxLayout()
        self.folder = QLineEdit(str(parent.w.wav._transfer_dir))
        folder.addWidget(self.folder)
        folder.addWidget(action(tr("Folder…"), self.browse))
        layout.addLayout(folder)
        count_text = tr("{0} mix" if count == 1 else "{0} mixes", count)
        layout.addWidget(hint(count_text + tr(" · Audible layers only. Stems share the mix start, tail and master gain. Source references and render settings are saved in JSON.")))
        self.export = controls(self, layout, tr("Export"))
        self.name.textChanged.connect(self.validate)
        self.folder.textChanged.connect(self.validate)
        self.validate()

    def browse(self):
        result = QFileDialog.getExistingDirectory(self, tr("Export folder"), self.folder.text())
        if result:
            self.folder.setText(result)

    def validate(self):
        self.export.setEnabled(bool(self.name.text().strip() and self.folder.text().strip()))

    def values(self):
        return Path(self.folder.text().strip()), self.name.text().strip(), self.output.currentData(), self.subtype.currentData()
