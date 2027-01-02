"""Library folder hierarchy derived from the index, without reading the media drive."""

import os
from collections import deque
from pathlib import Path

from PySide6.QtCore import QRectF, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTreeWidget, QTreeWidgetItem

from soundexplorer_services.search_results import FolderIndex, folder_key

from . import motion, theme
from .i18n import tr
from .icons import icon, renderer


class FolderTree(QTreeWidget):
    _batch_size = 384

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
        self._initial_library = None
        self._branches = {}
        self._scan_rows = []
        self._states = {}
        self._index = None
        self._pending = deque()
        self._target = None
        self._batch = QTimer(self)
        self._batch.setInterval(1)
        self._batch.timeout.connect(self._fill_batch)
        self.itemExpanded.connect(self._expand)
        self.itemCollapsed.connect(lambda item: self._remember(item, False))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Keep short rows full width and let deeper paths scroll past the sidebar edge.
        self.header().setMinimumSectionSize(self.viewport().width())

    def begin_refresh(self, library):
        # Leave the last valid tree visible until its replacement is ready.
        if library != self._library:
            self._reset_tree(library)

    def discard_folder(self, directory, selected):
        index = self._index
        if index is None:
            return
        root = folder_key(directory)

        def keep(key):
            return key != root and not key.startswith(root + os.sep)

        counts = {index.paths[key]: n for key, n in index.direct.items() if keep(key)}
        roots = [index.paths[key] for key, imported in index.roots if imported and keep(key)]
        # A collapsed root may never have emitted a collapse signal. Preserve it
        # when the new one-root tree would otherwise expand automatically.
        for key, branch in self._branches.items():
            if keep(key) and key in branch:
                self._remember(branch[key], branch[key].isExpanded())
        self.populate(counts, roots, selected)

    def _reset_tree(self, library):
        self._scan_rows.clear()
        if self._initial_library is None:
            self._initial_library = library
        self._library = library
        self._batch.stop()
        self._pending.clear()
        self._target = None
        self._index = None
        self._branches.clear()
        self.clear()

    def populate(self, counts, roots, selected):
        with QSignalBlocker(self):
            self.setAnimated(False)
            self._reset_tree(self._library)
            index = counts if isinstance(counts, FolderIndex) else FolderIndex.build(counts, roots)
            self._index = index
            self._closed_icon, self._open_icon = icon("folder"), icon("folder_open")
            all_files = QTreeWidgetItem(self, [tr("All Files ({0:,})", index.total)])
            all_files.setIcon(0, self._closed_icon)
            all_files.setData(0, Qt.UserRole, "")
            self._eager = len(index.paths) <= self._batch_size
            expand_root = self._library == self._initial_library and self._eager and len(roots) == 1
            self._pending.append((None, self, iter(index.roots), expand_root))
            self._fill_batch()
            if selected:
                self.reveal(selected)
            else:
                self.setCurrentItem(all_files)
            self.sync_motion()
        return index.total

    def _remember(self, item, expanded):
        key = item.data(0, Qt.UserRole + 1)
        if key:
            self._states.setdefault(self._library, {})[tuple(key)] = expanded

    def _expand(self, item):
        self._remember(item, True)
        if not item.childCount() and item.data(0, Qt.UserRole + 1):
            root, node = item.data(0, Qt.UserRole + 1)
            self._queue_children(root, node, item, False)
            self._fill_batch()

    def _queue_children(self, root, node, item, expand):
        children = self._index.children.get(node, ())
        if children:
            self._pending.appendleft((root, item, iter(children), expand and len(children) == 1))

    def _fill_batch(self):
        states = self._states.get(self._library, {})
        with QSignalBlocker(self):
            remaining = self._batch_size
            while self._pending and remaining:
                branch, parent, iterator, expand = self._pending[0]
                entry = next(iterator, None)
                if entry is None:
                    self._pending.popleft()
                    continue
                remaining -= 1
                if branch is None:
                    node, imported = entry
                    root = node
                    self._branches[root] = {}
                else:
                    root, node, imported = branch, entry, False
                path = self._index.paths[node]
                label = os.path.basename(path) or path
                item = QTreeWidgetItem(parent, [f"{label} ({self._index.totals[node]:,})"])
                item.setIcon(0, self._open_icon if imported else self._closed_icon)
                item.setData(0, Qt.UserRole, path)
                item.setData(0, Qt.UserRole + 1, (root, node))
                item.setToolTip(0, path)
                self._branches[root][node] = item
                if node in self._index.children:
                    if self._index.direct[node]:
                        item.setToolTip(0, path + "\n" + tr(
                            "{0:,} files here · Right-click to show this folder only", self._index.direct[node]
                        ))
                    item.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)
                    expanded = states.get((root, node), expand)
                    if expanded or self._eager:
                        self._queue_children(root, node, item, expanded)
                    item.setExpanded(expanded)
        if self._pending:
            self._batch.start()
        else:
            self._batch.stop()
        if self._target:
            directory, nearest = self._target
            self._target = None
            self.reveal(directory, nearest=nearest)

    def set_scan_status(self, folders, *, reveal=None):
        """Decorate indexed roots or add non-selectable pending rows without querying the disk."""
        with QSignalBlocker(self):
            for item, original in self._scan_rows:
                if original is None:
                    self.takeTopLevelItem(self.indexOfTopLevelItem(item))
                else:
                    item.setText(0, original)
            self._scan_rows.clear()
            position = 1 if self.topLevelItemCount() else 0
            for directory, state in folders:
                root = Path(directory)
                key = folder_key(directory)
                item = self._branches.get(key, {}).get(key)
                if item is None:
                    item = QTreeWidgetItem()
                    item.setFlags(Qt.ItemIsEnabled)
                    item.setToolTip(0, directory)
                    item.setIcon(0, icon("folder"))
                    self.insertTopLevelItem(position, item)
                    position += 1
                    self._scan_rows.append((item, None))
                    label = root.name or directory
                else:
                    label = item.text(0)
                    self._scan_rows.append((item, label))
                item.setText(0, f"{state} · {label}")
                if reveal and root == Path(reveal):
                    self.scrollToItem(item)
                    self.horizontalScrollBar().setValue(0)

    def reveal(self, directory, *, nearest=False):
        folder = Path(os.path.normpath(directory))
        chain = [folder_key(path) for path in (folder, *folder.parents)]
        for depth, root in enumerate(chain):
            if root not in self._branches:
                continue
            items = self._branches[root]
            item = items[root]
            for node in reversed(chain[:depth]):
                if node not in self._index.paths:
                    if nearest:
                        break
                    return
                with QSignalBlocker(self):
                    item.setExpanded(True)
                    self._expand(item)
                if node not in items:
                    if self._pending:
                        self._target = directory, nearest
                    return
                item = items[node]
            self.setCurrentItem(item)
            self.scrollToItem(item)
            QTimer.singleShot(0, self, self._align_selection)
            return
        if self._pending:
            self._target = directory, nearest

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
