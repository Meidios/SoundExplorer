"""Library scopes and similarity controls shared by the search bar and results."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from soundexplorer_core.analysis import FEATURE_WEIGHTS

from .chrome import ShortcutMenu, button
from .i18n import tr
from .motion import bind_menu
from .shortcuts import shortcut_hint
from .studio_controls import DragSpinBox


def scope_text(tab):
    if tab is None or tab.library_scope is None:
        return ""
    if tab.library_scope:
        return tr("Libraries · ") + ", ".join(tab.library_scope)
    return tr("Authorized libraries") if tab.authorized_only else tr("All libraries")


def search_scope_button(window):
    trigger = button("library", tr("Search scope and similarity"))
    menu = ShortcutMenu(trigger)
    bind_menu(trigger, menu)

    def populate():
        menu.clear()
        menu.addAction(tr("Current library"), lambda: window._set_scope(None))
        menu.addAction(tr("All libraries"), lambda: window._set_scope(()))
        menu.addAction(tr("Choose libraries…"), lambda: choose_scope(window))
        menu.addAction(tr("Refine current results…"), lambda: refine_results(window))
        for name, names in window._settings.get("library_groups", {}).items():
            menu.addAction(name, lambda checked=False, group=names: window._set_scope(tuple(group)))
        menu.addSeparator()
        menu.addAction(shortcut_hint(window, tr("Similarity in All Databases"), "similar_all", menu=True), window._similarity_all)
        menu.addAction(tr("Similar to selection…"), window._similarity_selection).setEnabled(
            bool(window._loaded_fp and window.wav.timeline.selection)
        )
        menu.addAction(tr("Similar segments to selection…"), window._segment_similarity_selection).setEnabled(
            bool(window._loaded_fp and window.wav.timeline.selection)
        )
        menu.addAction(tr("Similar to audio file…"), lambda: external_reference(window))
        menu.addAction(tr("Similarity weights…"), lambda: similarity_weights(window))

    menu.aboutToShow.connect(populate)
    return trigger


class FacetDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle(tr("Refine current results"))
        self.resize(530, 480)
        self.databases = dict(zip(window.dbmgr.library_paths(), window.dbmgr.list_libs()))
        self.fixed_scope = window._collection_filter is not None or bool(window._folder_filter) or window._active_tab.authorized_only
        self.counts = {}
        self.token = window._filter_token
        layout = QVBoxLayout(self)
        self.group = QComboBox()
        for key, label in (("database", tr("Database")), ("library", tr("Library")), ("cat", tr("Category")),
                           ("subcat", tr("Subcategory")), ("tag", tr("Keywords")), ("fmt", tr("Format")), ("sr", tr("Sample rate")),
                           ("channels", tr("Channels")), ("path", tr("Folder"))):
            self.group.addItem(label, key)
        self.query = QLineEdit()
        self.query.setPlaceholderText(tr("Counting matches…"))
        self.items = QListWidget()
        self.items.setSelectionMode(QListWidget.ExtendedSelection)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.include = self.buttons.addButton(tr("Include"), QDialogButtonBox.AcceptRole)
        self.exclude = self.buttons.addButton(tr("Exclude"), QDialogButtonBox.ActionRole)
        self.include.clicked.connect(self.accept)
        self.exclude.clicked.connect(lambda: self.done(2))
        self.buttons.rejected.connect(self.reject)
        for widget in (self.group, self.query, self.items, self.buttons):
            layout.addWidget(widget)
        self.items.itemSelectionChanged.connect(self.validate)
        self.group.currentIndexChanged.connect(self.populate)
        self.query.textChanged.connect(self.populate)
        window._search.counts.connect(self.ready)
        self.validate()

    def ready(self, token, counts, message):
        if token == self.token:
            self.counts = counts
            self.query.setPlaceholderText(message or tr("Find a value"))
            self.populate()

    def validate(self):
        selected = bool(self.items.selectedItems())
        database = self.group.currentData() == "database"
        can_filter = selected and not (database and self.fixed_scope)
        self.include.setEnabled(can_filter)
        self.exclude.setEnabled(can_filter and (not database or len(self.items.selectedItems()) < len(self.counts["database"])))

    def populate(self):
        self.items.clear()
        key = self.group.currentData()
        needle = self.query.text().casefold()
        if key not in self.counts:
            return
        for value, count in self.counts[key].most_common():
            label = self.databases.get(value, value) if key == "database" else value
            if needle in label.casefold():
                item = QListWidgetItem(f"{label}    ·    {count:,}", self.items)
                item.setData(Qt.UserRole, label)
        self.validate()


def refine_results(window):
    window._filter_token += 1
    dialog = FacetDialog(window)
    window._search.request_counts(dialog.token)
    action = dialog.exec()
    key = dialog.group.currentData()
    values = [item.data(Qt.UserRole) for item in dialog.items.selectedItems()]
    dialog.deleteLater()
    if not action or not values:
        return
    if key == "database":
        if action == 2:
            values = [dialog.databases[path] for path in dialog.counts[key] if dialog.databases[path] not in values]
        window._set_scope(tuple(values))
        return
    prefix = "-" if action == 2 else ""
    terms = " ".join(f'{prefix}{key}:"{value}"' for value in values)
    window.inp.setText((window.inp.text() + " " + terms).strip())
    window._on_search_committed(window.inp.text())


def choose_scope(window):
    dialog = QDialog(window)
    dialog.setWindowTitle(tr("Search libraries"))
    dialog.resize(380, 430)
    layout = QVBoxLayout(dialog)
    choices = QListWidget()
    layout.addWidget(choices)
    names = window.dbmgr.list_libs()
    selected = window._active_tab.library_scope
    if selected is None:
        selected = (window._lib_name,)
    for name in names:
        item = QListWidgetItem(name, choices)
        item.setCheckState(Qt.Checked if not selected or name in selected else Qt.Unchecked)
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    layout.addWidget(buttons)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)

    def chosen():
        return tuple(name for i, name in enumerate(names) if choices.item(i).checkState() == Qt.Checked)

    def save():
        name, accepted = QInputDialog.getText(dialog, tr("Save library group"), tr("Name"))
        if accepted and name.strip() and chosen():
            window._settings.setdefault("library_groups", {})[name.strip()] = list(chosen())
            dialog.accept()

    save_button = buttons.addButton(tr("Save group…"), QDialogButtonBox.ActionRole)
    save_button.clicked.connect(save)

    def validate():
        for control in (save_button, buttons.button(QDialogButtonBox.Ok)):
            control.setEnabled(bool(chosen()))

    choices.itemChanged.connect(validate)
    validate()
    if dialog.exec():
        window._set_scope(chosen())
    dialog.deleteLater()


def similarity_weights(window):
    dialog = QDialog(window)
    dialog.setWindowTitle(tr("Similarity weights"))
    layout = QFormLayout(dialog)
    inputs = {}
    weights = window._settings.get("similarity_weights", {})
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel | QDialogButtonBox.RestoreDefaults)

    def validate():
        buttons.button(QDialogButtonBox.Ok).setEnabled(any(box.value() for box in inputs.values()))

    for key, default in FEATURE_WEIGHTS.items():
        spin = DragSpinBox()
        spin.setRange(0, 200)
        spin.setSuffix(" %")
        spin.setValue(round(100 * weights.get(key, default)))
        inputs[key] = spin
        spin.valueChanged.connect(validate)
        layout.addRow(key.replace("_", " ").capitalize().replace("lufs", "LUFS"), spin)

    def reset():
        for key, box in inputs.items():
            box.setValue(round(100 * FEATURE_WEIGHTS[key]))

    buttons.button(QDialogButtonBox.RestoreDefaults).clicked.connect(reset)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addRow(buttons)
    validate()
    if dialog.exec():
        window._settings["similarity_weights"] = {key: box.value() / 100 for key, box in inputs.items()}
        window.space.reset_reference()
        if window._results.reference:
            window._refresh(reference=window._results.reference)
    dialog.deleteLater()


class ReferenceDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle(tr("Similar to audio file"))
        self.setAcceptDrops(True)
        self.resize(530, 160)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("Drop a reference file or paste its location")))
        row = QHBoxLayout()
        self.path = QLineEdit()
        self.path.setAcceptDrops(False)
        row.addWidget(self.path)
        browse = QPushButton(tr("Browse…"))
        browse.clicked.connect(self.browse)
        row.addWidget(browse)
        layout.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(tr("Search all libraries"))
        buttons.button(QDialogButtonBox.Ok).setEnabled(False)
        self.path.textChanged.connect(lambda text: buttons.button(QDialogButtonBox.Ok).setEnabled(bool(text.strip())))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("Reference"), "", tr("Audio (*.wav *.aif *.aiff *.flac *.mp3)"))
        if path:
            self.path.setText(path)

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile():
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.path.setText(event.mimeData().urls()[0].toLocalFile())
        event.acceptProposedAction()


def external_reference(window):
    dialog = ReferenceDialog(window)
    if dialog.exec():
        path = str(Path(dialog.path.text().strip().strip('"')))
        window._search_by_similarity(path, all_databases=True, external=True)
    dialog.deleteLater()
