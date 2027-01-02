"""Docked and floating views share one UCS tree and one search selection."""

from PySide6.QtCore import QByteArray, QModelIndex, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionTab,
    QTabBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from . import motion, signal_graphics, theme
from .chrome import SegmentSwitch, button, describe
from .i18n import is_chinese, tr
from .icons import icon
from .motion import SlidingSelection, bind_menu, reveal_page
from .ucs import UCSCatalogMenu
from .ucs_review import show_review
from .ucs_symbols import SYMBOLS


class UCSLabels(QStyledItemDelegate):
    """Wrap long display labels at field boundaries without changing item data."""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if index.column():
            option.palette.setColor(QPalette.Text, QColor(theme.colors.muted))
            return
        tree = self.parent()
        child = index.parent().isValid()
        levels = int(tree.rootIsDecorated()) + int(child and not tree.rootIndex().isValid())
        width = tree.columnWidth(0) - levels * tree.indentation() - 14
        if not child:
            width -= tree.iconSize().width() + 6
        measure = option.fontMetrics.horizontalAdvance
        if measure(option.text) <= width:
            return
        name, _, code = option.text.partition("    ")
        # Qt's item text layout uses line separators for explicit breaks.
        if measure(name) > width:
            name = name.replace(" （", "\u2028（", 1)
        option.text = name + ("\u2028" + code if code else "")

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if size.height() > option.fontMetrics.height() + 16:
            # Leave room for the tree's vertical padding on multiline rows.
            size.setHeight(size.height() + 8)
        return size


class InspectorTabs(QTabBar, SlidingSelection):
    """Center the icon and text together as the inspector expands."""

    def __init__(self):
        super().__init__()
        self.init_slide()
        self.confirm = motion.Tween(self)
        self.currentChanged.connect(self._switch)

    @staticmethod
    def _signal_marker(rect):
        # Match #inspectorTabs margins, the transparent border and signal-cut.svg.
        bounds = QRectF(rect).adjusted(3, 1, -3, -2)
        cut = min(32., bounds.height())
        path = QPainterPath(bounds.topLeft())
        path.lineTo(bounds.topRight())
        path.lineTo(bounds.right() - cut / 4, bounds.top() + cut)
        path.lineTo(bounds.right() - cut / 4, bounds.bottom())
        path.lineTo(bounds.bottomLeft())
        path.closeSubpath()
        return path

    def paintEvent(self, event):
        with QPainter(self) as painter:
            options = []
            path = None
            for index in range(self.count()):
                option = QStyleOptionTab()
                self.initStyleOption(option, index)
                options.append(option)
                if index != self.currentIndex():
                    self.style().drawControl(QStyle.CE_TabBarTabShape, option, painter, self)
            if self.currentIndex() >= 0:
                marker = QStyleOptionTab(options[self.currentIndex()])
                marker.rect = self.slide_rect(self.tabRect)
                self.style().drawControl(QStyle.CE_TabBarTabShape, marker, painter, self)
                if theme.signal:
                    path = self._signal_marker(marker.rect)
            if self.count() > 2 and self.confirm.level:
                target = self.tabRect(2).adjusted(2, 2, -2, -2)
                painter.fillRect(target, motion.accent(.25 * self.confirm.level))
                if theme.signal:
                    signal_graphics.scan(painter, target, 1 - self.confirm.level)
            for option in options:
                if path is not None:
                    motion.split_label(painter, option.rect, option.text, option.icon, option.iconSize, path,
                                       enabled=bool(option.state & QStyle.State_Enabled),
                                       hot=bool(option.state & QStyle.State_MouseOver))
                    continue
                # The tab style reserves 4 px on each side and 4 px between icon and text.
                label_width = option.fontMetrics.horizontalAdvance(option.text) + option.iconSize.width() + 12
                inset = max(0, (option.rect.width() - label_width) // 2)
                option.rect = option.rect.adjusted(inset, 0, -inset, 0)
                self.style().drawControl(QStyle.CE_TabBarTabLabel, option, painter, self)


class UCSCatalogView(QFrame):
    TREE, LIST, ICONS = range(3)
    SEARCH_ROLE = Qt.UserRole + 1

    def __init__(self, manager, *, wrap_labels=False):
        super().__init__()
        self.setObjectName("ucsBrowser")
        self.manager = manager
        self.manager.changed.connect(self.reload)
        self.items = {}
        self.counts = None
        self.expanded = set()
        self.mode = self.TREE
        self.filtering = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 4)
        layout.setSpacing(4)
        top = QHBoxLayout()
        self.back = button("back", tr("All UCS categories"), 26)
        self.back.clicked.connect(self.go_back)
        self.back.hide()
        top.addWidget(self.back)
        self.search = QLineEdit()
        self.search.setAccessibleName(tr("Search UCS categories"))
        self.search.setPlaceholderText(tr("Search UCS or CatID"))
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icon("search"), QLineEdit.LeadingPosition)
        self.search.textChanged.connect(self.filter_items)
        top.addWidget(self.search, 1)
        layout.addLayout(top)
        self.tree = QTreeWidget()
        self.tree.setAccessibleName(tr("UCS categories"))
        self.tree.setHeaderHidden(True)
        wrap_labels = wrap_labels or is_chinese()
        self.tree.setUniformRowHeights(not wrap_labels)
        if wrap_labels:
            self.tree.setWordWrap(True)
            self.tree.setItemDelegate(UCSLabels(self.tree))
            self.tree.header().sectionResized.connect(self.tree.scheduleDelayedItemsLayout)
        self.tree.setIndentation(15)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tree.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.tree.setExpandsOnDoubleClick(False)
        self.tree.itemClicked.connect(self.choose)
        self.tree.itemActivated.connect(self.choose)
        layout.addWidget(self.tree, 1)
        tools = QHBoxLayout()
        tools.setSpacing(3)
        self.views = QButtonGroup(self)
        for index, (symbol, name) in enumerate((
            ("tree", tr("Category tree")), ("list", tr("Compact list")), ("grid", tr("Large icons"))
        )):
            action = button(symbol, name, 28)
            action.setCheckable(True)
            self.views.addButton(action, index)
            tools.addWidget(action)
        self.views.button(self.TREE).setChecked(True)
        self.views.idClicked.connect(self.set_view)
        tools.addStretch()
        self.tools = tools
        layout.addLayout(tools)

    def showEvent(self, event):
        super().showEvent(event)
        if not self.items:
            self.reload()

    def _display_name(self, category, sub=""):
        name = sub or category
        zh = self.manager.chinese_name(category, sub) if is_chinese() else ""
        return f"{name} （{zh}）" if zh and zh != name else name

    def reload(self):
        self.tree.clear()
        self.items.clear()
        if not self.isVisible():
            return
        for category in self.manager.categories():
            parent = QTreeWidgetItem(self.tree, [self._display_name(category)])
            parent.setData(0, Qt.UserRole, (category, "", ""))
            parent.setToolTip(0, parent.text(0))
            self.items[category] = parent
            category_terms = self.manager.label(category)
            parent.setData(0, self.SEARCH_ROLE, category_terms.casefold())
            for sub, code in self.manager.subcategories(category):
                child = QTreeWidgetItem(parent, [f"{self._display_name(category, sub)}    {code}".rstrip()])
                child.setData(0, Qt.UserRole, (category, sub, code))
                terms = f"{category_terms} {self.manager.label(category, sub)} {code}"
                child.setData(0, self.SEARCH_ROLE, terms.casefold())
                child.setToolTip(0, f"{parent.text(0)} / {child.text(0)}")
        self.tree.setToolTip(f"UCS {self.manager.version}")
        self.set_view(self.mode)

    def _remember_expansion(self):
        if self.mode == self.TREE and not self.filtering:
            self.expanded = {name for name, item in self.items.items() if item.isExpanded()}

    def set_view(self, mode):
        self._remember_expansion()
        self.mode = mode
        self.views.button(mode).setChecked(True)
        self.tree.setRootIsDecorated(mode == self.TREE)
        self.tree.setItemsExpandable(mode == self.TREE)
        self.tree.setIconSize(QSize(30, 30) if mode == self.ICONS else QSize(16, 16))
        for name, item in self.items.items():
            symbol = "ucs:" + name
            item.setIcon(0, icon(symbol if mode == self.ICONS and symbol in SYMBOLS else "folder"))
            item.setExpanded(mode == self.TREE and name in self.expanded)
        self.go_back()
        self.filter_items()

    def go_back(self):
        self.tree.setRootIndex(QModelIndex())
        self.back.hide()

    def filter_items(self, text=None):
        terms = self.search.text().casefold().split()
        if text is not None:
            self.go_back()
        if terms:
            self._remember_expansion()
        self.filtering = bool(terms)
        for name, item in self.items.items():
            if self.counts is not None and not self.counts.get((name, "")):
                item.setHidden(True)
                continue
            matches = False
            for i in range(item.childCount()):
                child = item.child(i)
                label = child.data(0, self.SEARCH_ROLE)
                visible = all(term in label for term in terms)
                if visible and self.counts is not None:
                    visible = bool(self.counts.get((name, child.data(0, Qt.UserRole)[1])))
                child.setHidden(not visible)
                matches |= visible
            # Some files only carry a top-level category, with no identified child.
            parent_match = self.counts is not None and all(term in item.data(0, self.SEARCH_ROLE) for term in terms)
            item.setHidden(not (matches or parent_match))
            leaf = self.counts is not None and not matches
            item.setChildIndicatorPolicy(
                QTreeWidgetItem.DontShowIndicator if leaf else QTreeWidgetItem.DontShowIndicatorWhenChildless
            )
            if self.mode == self.TREE:
                item.setExpanded(matches if terms else name in self.expanded)

    def choose(self, item, column):
        if item.parent() is not None or item.childIndicatorPolicy() == QTreeWidgetItem.DontShowIndicator:
            return
        if self.mode == self.TREE:
            item.setExpanded(True)
        else:
            self.tree.setRootIndex(self.tree.indexFromItem(item))
            self.back.show()
            self.back.setToolTip(tr("All categories · ") + item.text(0))


class UCSBrowser(UCSCatalogView):
    def __init__(self, window):
        super().__init__(window.ucs_mgr, wrap_labels=True)
        self.workspace = window
        self.dialog = None
        self._counts_token = 0
        self._counts_pending = False
        self.all_ucs = describe(QPushButton(tr("All UCS")), tr("All UCS categories"))
        self.library_ucs = describe(QPushButton(tr("This library")), tr("Show UCS categories found in this library"))
        self.scope = SegmentSwitch(((self.all_ucs, "ucs_wave"), (self.library_ucs, "library")))
        self.layout().insertWidget(0, self.scope)
        self.review = QPushButton("批量标注…" if is_chinese() else "Batch tagging…")
        self.review.clicked.connect(lambda: show_review(window))
        self.layout().insertWidget(1, self.review)
        self.library_ucs.toggled.connect(self._scope_changed)
        self.tree.setObjectName("ucsFiles")
        self.tree.setColumnCount(2)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.tree.setColumnHidden(1, True)
        self.notice = QLabel()
        self.notice.setAlignment(Qt.AlignCenter)
        self.notice.setWordWrap(True)
        self.notice.hide()
        self.layout().insertWidget(self.layout().indexOf(self.tree), self.notice, 1)
        self.manager.changed.connect(self.refresh_library)
        catalog = button("settings", tr("UCS catalog"), 28)
        bind_menu(catalog, UCSCatalogMenu(catalog, self.manager))
        self.tools.addWidget(catalog)
        self.pop = button("undock", tr("Open UCS in a separate window"), 28)
        self.pop.clicked.connect(self.toggle_popup)
        self.tools.addWidget(self.pop)

        panel = window.infoPanel
        panel.stack.removeWidget(panel.scroll)
        self.pages = QStackedWidget()
        self.pages.addWidget(panel.scroll)
        self.pages.addWidget(self)
        inspector = QFrame()
        inspector.setObjectName("inspectorPanel")
        group = QVBoxLayout(inspector)
        group.setContentsMargins(4, 5, 4, 2)
        group.setSpacing(4)
        panel.stack.addWidget(inspector, 1)
        self.tabs = InspectorTabs()
        self.tabs.setAccessibleName(tr("Inspector"))
        self.tabs.setExpanding(True)
        self.tabs.setIconSize(QSize(16, 16))
        self.tabs.addTab(icon("info", signal_checked=True), tr("Info"))
        self.tabs.addTab(icon("ucs_wave", signal_checked=True), "UCS")
        self.tabs.addTab(icon("clips", signal_checked=True), tr("Clips"))
        self.tabs.currentChanged.connect(self.switch)
        self.tabs.setDrawBase(False)
        self.tabs.setObjectName("inspectorTabs")
        group.addWidget(self.tabs)
        group.addWidget(self.pages, 1)

    def showEvent(self, event):
        super().showEvent(event)
        if self._counts_pending:
            self.refresh_library()

    def _notice(self, text=""):
        self.notice.setText(text)
        self.notice.setVisible(bool(text))
        self.tree.setVisible(not text)

    def _scope_changed(self, library):
        self.go_back()
        self.tree.setColumnHidden(1, not library)
        if library:
            self.refresh_library()
        else:
            self._counts_pending = False
            self._remember_expansion()
            self.counts = None
            self.filter_items()
            self._notice()

    def refresh_library(self):
        if not self.library_ucs.isChecked():
            return
        self._counts_token += 1
        self._counts_pending = not self.isVisible()
        if self._counts_pending:
            return
        self._remember_expansion()
        self.go_back()
        self._notice(tr("Loading UCS categories…"))
        catalog = {name: self.manager.subcategories(name) for name in self.manager.categories()}
        self.workspace._search.request_ucs_counts(self.workspace.db.path, catalog, self._counts_token)

    def counts_ready(self, token, counts):
        if token != self._counts_token or not self.library_ucs.isChecked() or self.workspace._closing:
            return
        self.counts = counts or {}
        if not counts:
            self._notice(tr("Could not load UCS categories") if counts is None else tr("No UCS categories in this library"))
            return
        for name, item in self.items.items():
            self._set_count(item, counts.get((name, "")))
            for i in range(item.childCount()):
                child = item.child(i)
                self._set_count(child, counts.get((name, child.data(0, Qt.UserRole)[1])))
        self.filter_items()
        self._notice()

    @staticmethod
    def _set_count(item, count):
        item.setText(1, f"{count:,}" if count else "")
        if count:
            item.setTextAlignment(1, Qt.AlignRight | Qt.AlignVCenter)

    def switch(self, index):
        if self.dialog and index == 1:
            self.tabs.setCurrentIndex(0)
            self.dialog.showNormal()
            self.dialog.raise_()
            self.dialog.activateWindow()
            return
        panel = self.workspace.infoPanel
        page = (panel.scroll, self, self.workspace.clips)[index]
        self.pages.setCurrentWidget(page)
        panel.setFocusProxy((panel.scroll, self.search, self.workspace.clips.list)[index])
        reveal_page(self.pages)

    def choose(self, item, column):
        self.workspace._filter_ucs(*item.data(0, Qt.UserRole), current_library=self.library_ucs.isChecked())
        super().choose(item, column)

    def sync_selection(self, filters):
        current = self.tree.currentItem()
        if current and current.data(0, Qt.UserRole) != (filters.category, filters.subcategory, filters.cateid):
            self.tree.setCurrentItem(None)

    def toggle_popup(self):
        if self.dialog:
            self.close_popup()
            return
        self.tabs.setCurrentIndex(0)
        self.pages.removeWidget(self)
        dialog = self.dialog = QDialog(self.workspace)
        dialog.setWindowTitle("UCS")
        dialog.setMinimumSize(268, 320)
        dialog.resize(max(300, self.workspace.infoPanel.width()), max(400, self.pages.height()))
        geometry = self.workspace._settings.get("ucs_geometry")
        if isinstance(geometry, str) and len(geometry) <= 1024:
            dialog.restoreGeometry(QByteArray.fromBase64(geometry.encode("utf-8")))
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self)
        describe(self.pop, tr("Dock UCS in inspector")).setIcon(icon("dock"))
        dialog.finished.connect(self.dock)
        dialog.show()
        self.show()
        self.search.setFocus()

    def close_popup(self):
        if self.dialog:
            self.dialog.close()

    def dock(self):
        dialog, self.dialog = self.dialog, None
        self.workspace._settings["ucs_geometry"] = bytes(dialog.saveGeometry().toBase64()).decode()
        self.pages.insertWidget(1, self)
        describe(self.pop, tr("Open UCS in a separate window")).setIcon(icon("undock"))
        self.tabs.setCurrentIndex(1)
        dialog.deleteLater()
