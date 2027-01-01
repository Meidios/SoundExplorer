from PySide6.QtCore import (
    Qt,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from soundexplorer_services.file_tasks import indexed_field, metadata_row

from .controls import AccentCheckBox
from .delegates import DragHandleDelegate
from .file_tasks import apply_metadata
from .i18n import add_options, tr
from .icons import icon
from .panels import METADATA_FIELDS
from .results import COL_LIBRARY, COL_MARK

MAX_LAYOUT_SLOTS = 9


class DragOrderList(QListWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragDropMode(QAbstractItemView.InternalMove)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setSelectionMode(QAbstractItemView.SingleSelection)


# ═══════════════════════════════════════════════════════════════
#  DIALOGS
# ═══════════════════════════════════════════════════════════════
class CollectionPicker(QDialog):
    def __init__(self, coldb, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Add to Collection"))
        self.setMinimumSize(300, 250)
        self.coldb = coldb
        self.chosen_id = None
        vb = QVBoxLayout(self)
        vb.setSpacing(8)
        vb.addWidget(QLabel(tr("Select a collection:")))
        self.lst = QListWidget()
        vb.addWidget(self.lst)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        vb.addWidget(bb)
        self._pop()

    def _pop(self):
        self.lst.clear()
        for row in self.coldb.list_collections():
            cid, name = row[0], row[1]
            cnt = self.coldb.get_collection_count(cid)
            it = QListWidgetItem(f"  {name}  ({cnt})")
            it.setData(Qt.UserRole, cid)
            self.lst.addItem(it)

    def accept(self):
        it = self.lst.currentItem()
        (setattr(self, "chosen_id", it.data(Qt.UserRole)) if it else None)
        super().accept()


class LayoutSlotDialog(QDialog):
    def __init__(self, mode="save", parent=None, *, store):
        self.store = store
        super().__init__(parent)
        self.setWindowTitle(tr("Save Layout") if mode == "save" else tr("Load Layout"))
        self.setMinimumSize(380, 340)
        self.mode = mode
        self.chosen_slot = None
        vb = QVBoxLayout(self)
        vb.setSpacing(8)
        vb.addWidget(QLabel(tr("Select a layout slot:") if mode == "save" else tr("Select a layout to load:")))
        self.lst = QListWidget()
        vb.addWidget(self.lst)
        if mode == "save":
            nameRow = QHBoxLayout()
            nameRow.addWidget(QLabel(tr("Name:")))
            self.nameEdit = QLineEdit()
            nameRow.addWidget(self.nameEdit)
            vb.addLayout(nameRow)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        vb.addWidget(bb)
        self._pop()
        self.lst.currentRowChanged.connect(self._on_row)

    def _pop(self):
        self.lst.clear()
        names = self.store.slot_names()
        for i in range(MAX_LAYOUT_SLOTS):
            name = names.get(i, "")
            data = self.store.load_layout(i)
            if name:
                label = tr("  Slot {0}:  {1}", i + 1, name)
            elif data:
                label = tr("  Slot {0}:  (saved)", i + 1)
            else:
                label = tr("  Slot {0}:  (empty)", i + 1)
            it = QListWidgetItem(label)
            it.setData(Qt.UserRole, i)
            self.lst.addItem(it)

    def _on_row(self, row):
        if self.mode == "save" and hasattr(self, "nameEdit"):
            names = self.store.slot_names()
            self.nameEdit.setText(names.get(row, ""))

    def accept(self):
        it = self.lst.currentItem()
        (setattr(self, "chosen_slot", it.data(Qt.UserRole)) if it else None)
        super().accept()


class ColumnVisibilityDialog(QDialog):
    """Column visibility + drag reorder."""

    def __init__(self, col_names, hidden_set, col_order, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Column Visibility & Order"))
        self.setMinimumSize(420, 520)
        vb = QVBoxLayout(self)
        vb.setSpacing(6)
        lbl1 = QLabel(tr("TABLE COLUMNS  (drag to reorder)"))
        lbl1.setObjectName("sidebarH")
        vb.addWidget(lbl1)
        self.base_list = DragOrderList()
        self.base_list.setItemDelegate(DragHandleDelegate(self.base_list))
        for li in col_order:
            if li < len(col_names):
                it = QListWidgetItem(col_names[li])
                it.setData(Qt.UserRole, li)
                if li == COL_MARK:
                    it.setIcon(icon("check_box"))

                it.setFlags(it.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsDragEnabled)
                it.setCheckState(Qt.Unchecked if li in hidden_set else Qt.Checked)
                self.base_list.addItem(it)
        vb.addWidget(self.base_list, 1)
        self.pin = QCheckBox(tr("Freeze filename while scrolling"))
        self.compact = QCheckBox(tr("Compact rows"))
        self.auto_library = QCheckBox(tr("Show Library when space allows"))
        for field in (self.pin, self.compact, self.auto_library):
            vb.addWidget(field)
        self.auto_library.setChecked(True)
        self.base_list.itemChanged.connect(self._manual_library)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        vb.addWidget(bb)

    def _manual_library(self, item):
        if item.data(Qt.UserRole) == COL_LIBRARY:
            self.auto_library.setChecked(False)

    def get_hidden_base(self):
        return {
            self.base_list.item(i).data(Qt.UserRole)
            for i in range(self.base_list.count())
            if self.base_list.item(i).checkState() == Qt.Unchecked
        }

    def get_base_order(self):
        return [self.base_list.item(i).data(Qt.UserRole) for i in range(self.base_list.count())]


class UCSFieldPicker(QDialog):
    """Pick one catalog entry for the metadata draft without running a search."""

    def __init__(self, editor):
        from .ucs_browser import UCSCatalogView

        super().__init__(editor)
        self.setWindowTitle(tr("Choose UCS category"))
        self.resize(520, 540)
        layout = QVBoxLayout(self)
        self.catalog = UCSCatalogView(editor.parent().ucs_mgr)
        layout.addWidget(self.catalog, 1)
        self.checks = {}
        fields = QHBoxLayout()
        for key, title in METADATA_FIELDS:
            if key in ("category", "subcategory", "cateid"):
                control = self.checks[key] = AccentCheckBox(tr(title))
                control.setChecked(True)
                fields.addWidget(control)
        layout.addLayout(fields)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.apply = buttons.addButton(tr("Use selection"), QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.catalog.tree.itemSelectionChanged.connect(self._validate)
        self.catalog.tree.itemCollapsed.connect(self._validate)
        self.catalog.tree.itemExpanded.connect(self._validate)
        self.catalog.views.idClicked.connect(self.catalog.tree.clearSelection)
        self.catalog.back.clicked.connect(self.catalog.tree.clearSelection)
        self.catalog.search.textChanged.connect(self._validate)
        self.catalog.tree.itemActivated.connect(self._activate)
        for control in self.checks.values():
            control.toggled.connect(self._validate)
        self._validate()
        self.catalog.search.setFocus()

    def selection(self):
        item = self.catalog.tree.currentItem()
        if not item or not item.isSelected() or item.isHidden() or not item.parent() or item.parent().isHidden():
            return {}
        if self.catalog.mode == self.catalog.TREE and not item.parent().isExpanded():
            return {}
        category, sub, code = item.data(0, Qt.UserRole)
        values = {"category": category, "subcategory": sub, "cateid": code}
        return {key: value for key, value in values.items() if value and self.checks[key].isChecked()}

    def _validate(self):
        self.apply.setEnabled(bool(self.selection()))

    def _activate(self, item, column):
        if self.selection():
            self.accept()


class MetadataEditorDialog(QDialog):
    def __init__(self, file_paths, db, parent=None, *, sources=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Metadata Editor"))
        self.setMinimumSize(590, 460)
        self.resize(700, 540)
        self.file_paths = list(dict.fromkeys(file_paths))
        self.db = db
        self.sources = sources or {}
        self.changed = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        count = len(self.file_paths)
        heading = QLabel(tr("Original files  ·  {0:,}", count))
        heading.setObjectName("product")
        header = QHBoxLayout()
        header.addWidget(heading, 1)
        self.ucs_button = QPushButton(icon("ucs"), "UCS…")
        self.ucs_button.setAccessibleName(tr("Choose UCS category"))
        self.ucs_button.setAutoDefault(False)
        self.ucs_button.clicked.connect(self._choose_ucs)
        self.ucs_button.setEnabled(bool(count and getattr(parent, "ucs_mgr", None)))
        header.addWidget(self.ucs_button)
        layout.addLayout(header)
        scope = QPlainTextEdit()
        scope.setPlainText("\n".join(self.file_paths))
        scope.setReadOnly(True)
        scope.setTabChangesFocus(True)
        scope.setAccessibleName(tr("Files to update"))
        scope.setMinimumHeight(54)
        layout.addWidget(scope, 1)
        form = QGridLayout()
        form.setSpacing(8)
        form.setColumnStretch(2, 1)
        self.fields, self.modes = {}, {}
        row = metadata_row(db, self.file_paths[0], self.sources) if count == 1 else None
        for i, (key, title) in enumerate(METADATA_FIELDS):
            mode = self.modes[key] = QComboBox()
            title = tr(title)
            add_options(mode, ["Keep", "Fill blanks", "Replace", "Clear"])
            mode.setAccessibleName(tr("{0} action", title))
            field = self.fields[key] = QLineEdit()
            field.setAccessibleName(title)
            if row:
                field.setText(indexed_field(row, key))
            elif count > 1:
                field.setPlaceholderText(tr("Multiple files"))
            field.textChanged.connect(lambda text, m=mode: self._edited(m))
            mode.currentIndexChanged.connect(lambda _, m=mode, f=field: self._mode_changed(f, m.currentData()))
            form.addWidget(QLabel(title), i, 0)
            form.addWidget(mode, i, 1)
            form.addWidget(field, i, 2)
        layout.addLayout(form)
        self.note = QLabel()
        self.note.setObjectName("secondary")
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.save = bb.button(QDialogButtonBox.Save)
        bb.addButton(tr("Batch tools and CSV…"), QDialogButtonBox.ActionRole).clicked.connect(self._batch)
        self.save.setText(tr("Write to {0:,} file" if count == 1 else "Write to {0:,} files", count))
        bb.accepted.connect(self._apply)
        bb.rejected.connect(self.reject)
        layout.addWidget(bb)
        self._validate()

    def _choose_ucs(self):
        picker = UCSFieldPicker(self)
        if picker.exec() == QDialog.Accepted:
            for key, value in picker.selection().items():
                mode = self.modes[key]
                if mode.currentData() == "Clear":
                    mode.setCurrentIndex(mode.findData("Keep"))
                self.fields[key].setText(value)
                self._edited(mode)
        picker.deleteLater()

    def _batch(self):
        from .metadata_tools import BatchMetadata

        if BatchMetadata(self).exec():
            self.changed = True
            self.accept()

    def _edited(self, mode):
        if mode.currentData() == "Keep":
            mode.setCurrentIndex(mode.findData("Replace" if len(self.file_paths) == 1 else "Fill blanks"))
        self._validate()

    def _mode_changed(self, field, action):
        field.setEnabled(action != "Clear")
        self._validate()

    def _validate(self):
        actions = {k: m.currentData() for k, m in self.modes.items() if m.currentData() != "Keep"}
        invalid = any(a != "Clear" and not self.fields[k].text().strip() for k, a in actions.items())
        self.save.setEnabled(bool(actions and self.file_paths) and not invalid)
        clears = [tr(label) for key, label in METADATA_FIELDS if actions.get(key) == "Clear"]
        self.note.setText(
            tr("Enter a value or choose Clear to remove the field.")
            if invalid
            else tr("Clear from every selected file · ") + ", ".join(clears)
            if clears
            else tr("Keep leaves the field unchanged. Fill blanks skips existing values. Replace overwrites them.")
        )
        return actions

    def _apply(self):
        actions = self._validate()
        if not self.save.isEnabled():
            return
        updates = {k: "" if a == "Clear" else self.fields[k].text().strip() for k, a in actions.items()}
        fill = {k for k, a in actions.items() if a == "Fill blanks"}
        self.changed = apply_metadata(self, updates, fill=fill)
        if self.changed:
            self.accept()


class LibraryDialog(QDialog):
    def __init__(self, dbmgr, current, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Library Manager"))
        self.setMinimumSize(400, 320)
        self.dbmgr = dbmgr
        self.chosen = current
        vb = QVBoxLayout(self)
        vb.setSpacing(10)
        self.lst = QListWidget()
        vb.addWidget(self.lst)
        hb = QHBoxLayout()
        self.bN = QPushButton(tr("New"))
        self.bR = QPushButton(tr("Rename"))
        self.bD = QPushButton(tr("Delete"))
        for b in (self.bN, self.bR, self.bD):
            b.setFixedHeight(32)
        hb.addWidget(self.bN)
        hb.addWidget(self.bR)
        hb.addWidget(self.bD)
        vb.addLayout(hb)
        info = QLabel(tr("Library changes take effect immediately."))
        info.setObjectName("secondary")
        vb.addWidget(info)
        bb = QDialogButtonBox(QDialogButtonBox.Open | QDialogButtonBox.Close)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        self.lst.itemDoubleClicked.connect(self.accept)
        vb.addWidget(bb)
        self.bN.clicked.connect(self._new)
        self.bR.clicked.connect(self._ren)
        self.bD.clicked.connect(self._del)
        self._pop()

    def _pop(self):
        self.lst.clear()
        names = self.dbmgr.list_libs()
        self.bD.setEnabled(len(names) > 1)
        for n in names:
            it = QListWidgetItem(n)
            self.lst.addItem(it)
            if n == self.chosen:
                it.setSelected(True)
                self.lst.setCurrentItem(it)

    def _cur(self):
        it = self.lst.currentItem()
        return it.text() if it else None

    def _new(self):
        name, ok = QInputDialog.getText(self, tr("New Library"), tr("Library name:"))
        if ok and name.strip():
            if name.strip() in self.dbmgr.list_libs():
                return
            self.dbmgr.create(name.strip()).conn.close()
            self.parent()._populate_lib_list()
            self.chosen = name.strip()
            self._pop()

    def _ren(self):
        old = self._cur()
        if not old:
            return
        name, ok = QInputDialog.getText(self, tr("Rename"), tr("New name:"), text=old)
        if ok and name.strip() and name.strip() != old:
            if not self.parent()._rename_library(old, name.strip()):
                return
            if self.chosen == old:
                self.chosen = name.strip()
            self._pop()

    def _del(self):
        cur = self._cur()
        if not cur or len(self.dbmgr.list_libs()) <= 1:
            return
        if self.parent()._delete_library(cur):
            if self.chosen == cur:
                self.chosen = self.dbmgr.list_libs()[0]
            self._pop()

    def accept(self):
        it = self.lst.currentItem()
        (setattr(self, "chosen", it.text()) if it else None)
        super().accept()
