"""Collection targets in the file menu and the sidebar."""

from PySide6.QtCore import QEasingCurve, QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QListWidget, QStyle, QStyledItemDelegate

from . import motion, signal_graphics, theme
from .i18n import tr
from .icons import menu_icon


def collection_menu(menu, window, paths=None, *, source=None, folder=""):
    def add(target=None):
        if source:
            window._store_collection_scope(target, source, folder)
        elif target is not None:
            window._store_collection_paths(target, paths)
        else:
            window._new_collection_for_paths(paths)

    targets = menu.addMenu(menu_icon("collection_add"), tr("Add to Collection"))
    targets.setObjectName("contextMenu")
    for cid, name in window.coldb.list_collections():
        targets.addAction(
            menu_icon("collection_add"), name.replace("&", "&&"),
            lambda checked=False, target=cid: add(target),
        )
    if not targets.isEmpty():
        targets.addSeparator()
    targets.addAction(menu_icon("plus"), tr("New collection…"), lambda: add())


class _CollectionDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        view = self.parent()
        if view.confirm.level and index.data(Qt.UserRole) == view.confirmed and view.drop_row < 0:
            bounds = option.rect.adjusted(2, 1, -2, -1)
            painter.fillRect(bounds, motion.accent(.26 * view.confirm.level))
            if theme.signal:
                signal_graphics.scan(painter, bounds, 1 - view.confirm.level)

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        row = self.parent().drop_row
        if row >= 0:
            # Highlight the destination without changing the active search scope.
            option.state &= ~QStyle.State_Selected
            if row == index.row():
                option.state |= QStyle.State_Selected


class CollectionList(QListWidget):
    filesDropped = Signal(int, object)

    def __init__(self):
        super().__init__()
        self.drop_row = -1
        self.confirmed = None
        self.confirm = motion.Tween(self.viewport())
        self._sources = {}
        self.setItemDelegate(_CollectionDelegate(self))
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(False)

    def added(self, cid):
        self.confirmed = cid
        self.confirm.to(0, motion.CONFIRM_MS if theme.signal else 240, start=1., curve=QEasingCurve.InOutQuad)

    def bind(self, table):
        for view in (table, table.frozen):
            self._sources[view.viewport()] = view
            view.viewport().installEventFilter(self)
            view.dragCheckEnded.connect(self._highlight)

    def eventFilter(self, obj, event):
        # While DAW files are being checked/rendered, the source still owns the mouse.
        # A quick internal drop can use the selection immediately, including on slow storage.
        if event.type() in (QEvent.MouseMove, QEvent.MouseButtonRelease) and obj in self._sources:
            release = event.type() == QEvent.MouseButtonRelease
            paths = self._sources[obj].pending_drag_paths()
            left = event.button() == Qt.LeftButton if release else event.buttons() & Qt.LeftButton
            if paths and left:
                point = event.globalPosition().toPoint()
                viewport = self.viewport()
                local = viewport.mapFromGlobal(point)
                over_list = viewport.rect().contains(local) and QApplication.widgetAt(point) is viewport
                item = self.itemAt(local) if over_list else None
                self._highlight(self.row(item) if item and not release else -1)
                if release and item:
                    self._add(item, tuple(paths))
            elif release:
                self._highlight()
        return super().eventFilter(obj, event)

    def _accepts(self, event):
        source = event.source()
        return source is not None and source in self._sources.values() and bool(source.drag_paths)

    def _highlight(self, row=-1):
        if self.drop_row != row:
            if row >= 0 and self.confirm.level:
                self.confirm.snap()
            self.drop_row = row
            self.viewport().update()

    def dragEnterEvent(self, event):
        if self.count() and self._accepts(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if not self._accepts(event):
            event.ignore()
            return
        super().dragMoveEvent(event)  # Keep the view's edge scrolling.
        self._highlight(self.indexAt(event.position().toPoint()).row())
        if self.drop_row >= 0:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self._highlight()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self._highlight()
        item = self.itemAt(event.position().toPoint())
        if item is None or not self._accepts(event):
            event.ignore()
            return
        source = event.source()
        source.internal_drop = True
        event.acceptProposedAction()
        self._add(item, source.drag_paths)

    def _add(self, item, paths):
        cid = item.data(Qt.UserRole)
        QTimer.singleShot(0, self, lambda: self.filesDropped.emit(cid, paths))
