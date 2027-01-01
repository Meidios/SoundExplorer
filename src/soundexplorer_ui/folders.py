"""Library folder hierarchy derived from the index, without reading the media drive."""

import os
from collections import Counter, defaultdict
from pathlib import Path

from PySide6.QtCore import QRectF, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTreeWidget, QTreeWidgetItem

from . import motion, theme
from .i18n import tr
from .icons import icon, renderer


def _folder_hierarchy(counts, roots):
    imports = dict.fromkeys(Path(os.path.normpath(root)) for root in roots)
    totals = Counter()
    children = defaultdict(list)
    loose = []
    for directory, count in counts.items():
        folder = Path(os.path.normpath(directory))
        # Start at the outermost import. A nested import also shows its own
        # subtree at the top level, but each file contributes only once per path.
        parent = None
        for path in reversed((folder, *folder.parents)):
            if parent is None:
                if path not in imports:
                    continue
            elif path not in totals:
                children[parent].append(path)
            totals[path] += count
            parent = path
        if parent is None:
            # Individually dropped sounds have no registered folder above them.
            if folder not in totals:
                loose.append((folder, False))
            totals[folder] += count
    top = [(root, True) for root in imports if root in totals] + loose
    return top, children, totals


class FolderTree(QTreeWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("fTree")
        self.setHeaderHidden(True)
        self.setIndentation(14)
        self.setRootIsDecorated(True)
        self.header().setStretchLastSection(False)
        self.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self._library = None
        self._branches = {}
        self._expanded = {}

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Keep short rows full width and let deeper paths scroll past the sidebar edge.
        self.header().setMinimumSectionSize(self.viewport().width())

    def begin_refresh(self, library):
        if self._library != library:
            self._library = library
            self._expanded.clear()
        elif self._branches:
            self._expanded = {
                (root, path): item.isExpanded()
                for root, items in self._branches.items()
                for path, item in items.items() if item.childCount()
            }
        self._branches.clear()
        self.clear()

    def populate(self, counts, roots, selected):
        top, children, totals = _folder_hierarchy(counts, roots)
        total = sum(counts.values())
        closed_icon, open_icon = icon("folder"), icon("folder_open")

        def add_folder(root, path, parent, expand, folder_icon=closed_icon):
            item = QTreeWidgetItem(parent, [f"{path.name or path} ({totals[path]:,})"])
            item.setIcon(0, folder_icon)
            item.setData(0, Qt.UserRole, str(path))
            item.setToolTip(0, str(path))
            self._branches[root][path] = item
            if path in children:
                # Open the initial chain to the first choice, keeping every level visible.
                expanded = self._expanded.get((root, path), expand)
                for child in sorted(children[path]):
                    add_folder(root, child, item, expanded and len(children[path]) == 1)
                item.setExpanded(expanded)

        with QSignalBlocker(self):
            self.setAnimated(False)
            self._branches.clear()
            self.clear()
            all_files = QTreeWidgetItem(self, [tr("All Files ({0:,})", total)])
            all_files.setIcon(0, closed_icon)
            all_files.setData(0, Qt.UserRole, "")
            for root, imported in top:
                self._branches[root] = {}
                add_folder(root, root, self, True, open_icon if imported else closed_icon)
            if selected:
                self.reveal(selected)
            self.sync_motion()
        return total

    def reveal(self, directory, *, nearest=False):
        folder = Path(os.path.normpath(directory))
        # Prefer the closest separately imported root over another copy of its subtree.
        for root in (folder, *folder.parents):
            if root not in self._branches:
                continue
            items = self._branches[root]
            item = items.get(folder)
            if item is None and nearest:
                item = next(items[path] for path in folder.parents if path in items)
            if item is not None:
                parent = item.parent()
                while parent is not None:
                    parent.setExpanded(True)
                    parent = parent.parent()
                self.setCurrentItem(item)
                self.scrollToItem(item)
                QTimer.singleShot(0, self, self._align_selection)
            return

    def _align_selection(self):
        # Qt scrolls to the column. After it resizes, a deep label can still be off screen.
        item = self.currentItem()
        if item is None:
            return
        left = self.visualItemRect(item).left()
        if not self.indentation() <= left <= self.viewport().width() // 2:
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() + left - self.indentation())

    def drawBranches(self, painter, rect, index):
        # Keep the disclosure gutter separate from the item's selection and hover fill.
        painter.fillRect(rect, QColor(theme.colors.surface))
        if self.model().hasChildren(index):
            glyph = QRectF(rect)
            glyph.setLeft(glyph.right() - self.indentation())
            glyph = QRectF(glyph.center().x() - 6, glyph.center().y() - 6, 12, 12)
            symbol = "collapse" if self.isExpanded(index) else "expand"
            renderer(symbol, theme.colors.muted).render(painter, glyph)

    def sync_motion(self):
        self.setAnimated(not motion.reduced(self))

    def paintEvent(self, event):
        super().paintEvent(event)
        if theme.signal:
            with QPainter(self.viewport()) as painter:
                theme.paint_emblem(self, painter, serial=True)
