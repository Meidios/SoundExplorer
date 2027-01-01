import os
from dataclasses import asdict, dataclass

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import QLineEdit, QMenu, QTabBar

from soundexplorer_core.storage import AudioFilters

from .chrome import menu_section
from .i18n import tr
from .icons import menu_icon
from .results import TableSelection


@dataclass(eq=False)
class TabState:
    lib_name: str = ""
    folder_filter: str = ""
    collection_id: int | None = None
    authorized_only: bool = False
    search_text: str = ""
    label: str = "Browse"
    locked: bool = False
    custom_label: bool = False
    from_search_history: bool = False
    filters: AudioFilters = AudioFilters()
    marked: bool = False
    selection: TableSelection = TableSelection()
    candidates: tuple | None = None
    # None follows the active library, () means all, otherwise an explicit subset.
    library_scope: tuple[str, ...] | None = None
    reference: str | None = None
    reference_bounds: tuple[int, int] | None = None
    external_reference: bool = False
    segment_search: bool = False

    def serialize(self):
        return dict(
            label=self.label,
            custom_label=self.custom_label,
            lib_name=self.lib_name,
            folder_filter=self.folder_filter,
            collection_id=self.collection_id,
            authorized_only=self.authorized_only,
            search_text=self.search_text,
            filters=asdict(self.filters),
            marked=self.marked,
            selected_paths=self.selection.paths,
            selected_keys=self.selection.keys,
            current_path=self.selection.current,
            current_key=self.selection.current_key,
            scroll=self.selection.scroll,
            library_scope=self.library_scope,
            reference=self.reference,
            reference_bounds=self.reference_bounds,
            external_reference=self.external_reference,
            segment_search=self.segment_search,
        )

    @classmethod
    def restore(cls, data):
        scope = data.get("library_scope")
        bounds = data.get("reference_bounds")
        label = data.get("label", "Browse")
        generated = (
            "Browse",
            "Root",
            data.get("lib_name", "")[:18],
            "Search: " + data.get("search_text", "").strip()[:15],
            os.path.basename(data.get("folder_filter", ""))[:18],
        )
        legacy_custom = label not in generated and not str(label).startswith("Col: ")
        return cls(
            lib_name=data.get("lib_name", ""),
            library_scope=tuple(scope) if isinstance(scope, (list, tuple)) else None,
            reference=data.get("reference") or None,
            reference_bounds=tuple(bounds) if isinstance(bounds, (list, tuple)) and len(bounds) == 2 else None,
            external_reference=bool(data.get("external_reference")),
            segment_search=bool(data.get("segment_search")),
            folder_filter=data.get("folder_filter", ""),
            collection_id=data.get("collection_id"),
            authorized_only=data.get("authorized_only") is True,
            search_text=data.get("search_text", ""),
            label=label,
            locked=True,
            custom_label=bool(data.get("custom_label", legacy_custom)),
            filters=AudioFilters.restore(data.get("filters")),
            marked=bool(data.get("marked")),
            selection=TableSelection(
                tuple(data.get("selected_paths", ())),
                data.get("current_path"),
                data.get("scroll", 0),
                tuple(data.get("selected_keys", ())),
                data.get("current_key"),
            ),
        )


class ClosableTabBar(QTabBar):
    tabRenamed = Signal(int, str)
    tabDuplicateRequested = Signal(int)
    tabLockToggled = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTabsClosable(False)
        self.setMovable(True)
        self.setExpanding(False)
        self.setDrawBase(False)
        self._edit = None
        self._edit_idx = -1

    def mouseDoubleClickEvent(self, ev):
        idx = self.tabAt(ev.pos())
        (self._start_edit(idx) if idx >= 0 else super().mouseDoubleClickEvent(ev))

    def mousePressEvent(self, ev):
        if self._edit and not self._edit.geometry().contains(ev.pos()):
            self._finish_edit()
            return
        super().mousePressEvent(ev)

    def contextMenuEvent(self, ev):
        idx = self.tabAt(ev.pos())
        if idx < 0:
            return
        m = QMenu(self)
        menu_section(m, tr("Search tab"))
        a_ren = m.addAction(menu_icon("edit"), tr("Rename"))
        a_dup = m.addAction(menu_icon("copy"), tr("Duplicate"))
        a_del = m.addAction(menu_icon("trash"), tr("Delete"))
        menu_section(m, tr("Protection"))
        locked = self.tabData(idx)
        a_lock = m.addAction(menu_icon("unlock" if locked else "lock"), tr("Unlock") if locked else tr("Lock"))
        if self.count() <= 1 or locked:
            a_del.setEnabled(False)
        act = m.exec(ev.globalPos())
        m.deleteLater()
        if act == a_ren:
            self._start_edit(idx)
        elif act == a_dup:
            self.tabDuplicateRequested.emit(idx)
        elif act == a_del:
            self.tabCloseRequested.emit(idx)
        elif act == a_lock:
            self.tabLockToggled.emit(idx)

    def _start_edit(self, idx):
        if self._edit:
            self._finish_edit()
        rect = self.tabRect(idx)
        self._edit_idx = idx
        self._edit = QLineEdit(self)
        self._edit.setAccessibleName(tr("Rename search tab"))
        self._edit.setText(self.tabText(idx))
        self._edit.setGeometry(rect.adjusted(4, 2, -20, -2))
        self._edit.setObjectName("rename")
        self._edit.selectAll()
        self._edit.setFocus()
        self._edit.returnPressed.connect(self._finish_edit)
        self._edit.installEventFilter(self)
        self._edit.show()

    def eventFilter(self, obj, event):
        if obj == self._edit:
            if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Escape:
                self._cancel_edit()
                self.setFocus(Qt.OtherFocusReason)
                return True
            if event.type() == QEvent.FocusOut:
                QTimer.singleShot(0, self._finish_edit)
                return False
        return super().eventFilter(obj, event)

    def _cancel_edit(self):
        if self._edit:
            self._edit.deleteLater()
            self._edit = None
            self._edit_idx = -1

    def _finish_edit(self):
        if not self._edit:
            return
        new_text = self._edit.text().strip()
        idx = self._edit_idx
        self._edit.deleteLater()
        self._edit = None
        self._edit_idx = -1
        if new_text and idx >= 0:
            self.setTabText(idx, new_text)
            self.tabRenamed.emit(idx, new_text)
