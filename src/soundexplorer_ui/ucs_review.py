"""Local, opt-in tagging of unclassified files. All library edits happen after confirmation."""

import os
import queue
import sqlite3

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from soundexplorer_core import local_ucs
from soundexplorer_core.storage import METADATA_VERSION
from soundexplorer_services.term_search import Session

from .local_search import label, scope_request


def show_review(window, search=None):
    dialog = getattr(window, "ucs_review", None)
    if dialog is None:
        dialog = window.ucs_review = Review(window)
    if not dialog.isVisible():
        if (window._active_tab.candidates is not None or window._results.reference
                or tuple(window._databases()) != (window.db.path,)):
            QMessageBox.information(window, "UCS", label("请回到当前单个素材库的普通列表。",
                                                         "Open a regular list in the current library."))
            return
        dialog.start(search)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()


class Review(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.w = window
        self.session = None
        self.items = []
        self.setWindowTitle(label("UCS · 批量标注", "UCS · Batch tagging"))
        self.resize(920, 580)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        def row(*widgets):
            line = QHBoxLayout()
            for widget in widgets:
                expand = isinstance(widget, (QComboBox, QProgressBar, QLabel))
                line.addWidget(widget, 1 if expand else 0)
            layout.addLayout(line)

        def button(zh, en, slot):
            b = QPushButton(label(zh, en))
            b.setAutoDefault(False)
            b.clicked.connect(slot)
            return b

        def note():
            text = QLabel()
            text.setWordWrap(True)
            text.setTextFormat(Qt.PlainText)
            return text

        self.scope = note()
        self.selection = QCheckBox(label("仅主列表选中项", "Main selection only"))
        self.generate = button("列出未分类", "List unclassified", self.begin)
        self.more = button("下一批", "Next batch", lambda: self.begin(True))
        row(self.scope, self.selection, self.generate, self.more)
        layout.addWidget(QLabel(label("仅列出缺少 UCS 的整文件，每批最多 100 条。勾选并确认后才保存，原音不变。",
                                      "Up to 100 unclassified files per batch. Confirmed labels stay in this library.")))
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels([label("素材 · 勾选要保存的分类", "Check to save"),
                                              label("拟保存的分类", "Selected label")])
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.itemChanged.connect(self.buttons)
        self.table.currentCellChanged.connect(self.current)
        self.table.cellDoubleClicked.connect(self.play)
        layout.addWidget(self.table, 1)
        self.path = note()
        self.listen = button("试听", "Preview", self.play)
        self.stop = button("停止试听", "Stop audio", window._stop)
        row(self.path, self.listen, self.stop)
        self.manual = QComboBox()
        self.manual.setEditable(True)
        self.manual.setInsertPolicy(QComboBox.NoInsert)
        self.manual.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.manual.lineEdit().setPlaceholderText(label("按中文、英文或 CatID 查找其他分类", "Find a different category by name or CatID"))
        self.manual.completer().setFilterMode(Qt.MatchContains)
        self.manual.completer().setCaseSensitivity(Qt.CaseInsensitive)
        self.replace = button("应用到当前行", "Use for current row", self.set_choice)
        row(self.manual, self.replace)
        self.status = note()
        layout.addWidget(self.status)
        self.meter = QProgressBar()
        self.cancel = button("取消", "Cancel", self.cancel_job)
        row(self.meter, self.cancel)
        self.choose = button("全选本批", "Check batch", self.toggle)
        self.count = QLabel()
        self.undo = button("撤销上一批…", "Undo last batch…", self.restore)
        self.undo.setToolTip(label("撤销当前库最近一次保存的分类，保留后续编辑。", "Undo the latest library batch, preserving later edits."))
        self.save = button("确认并保存…", "Confirm and save…", self.apply)
        row(self.choose, self.count, self.undo, self.save)
        self.timer = QTimer(self, interval=100)
        self.timer.timeout.connect(self.poll)
        self.finished.connect(self.shutdown)
        window.ucs_mgr.changed.connect(self.reject)

    def stamp(self):
        w = self.w
        return (id(w._active_tab), id(w.db), w.db.path, w._lib_name, w._folder_filter, w._collection_filter,
                w._filters, w._show_marked_only, w.inp.text(), w._active_tab.library_scope,
                w._active_tab.candidates is not None, w._results.reference)

    def valid(self):
        return (self.session is not None and not self.w._closing and self.w._active_tab is not None
                and self.origin == self.stamp() and tuple(self.w._databases()) == (self.w.db.path,))

    def start(self, search):
        w = self.w
        self.session = Session()
        self.origin = self.stamp()
        self.text = (search.filter if search else w.inp).text().strip()
        self.selection.setChecked(bool(search and search.selection.isChecked()))
        scope = w._folder_filter or (label("当前集合", "Collection") if w._collection_filter is not None else "")
        parts = [w._lib_name, scope, self.text, label("沿用筛选", "Filters applied")]
        self.scope.setText("  ·  ".join(part for part in parts if part))
        manager = w.ucs_mgr
        self.catalog = tuple((cat, sub, code) for cat in manager.categories()
                             for sub, code in manager.subcategories(cat) if cat and sub and code)
        self.manual.clear()
        for entry in self.catalog:
            self.manual.addItem(self.display(entry), entry)
        self.manual.setCurrentIndex(-1)
        self.remaining = None
        self.busy(False)
        self.populate([])
        self.history()
        self.status.setText(label("列出未分类素材，选中一行试听，在下方搜索分类并应用到当前行。",
                                  "List unclassified files, preview a row and assign a category below."))
        self.timer.start()

    def display(self, entry):
        cat, sub, code = entry
        manager = self.w.ucs_mgr
        return f"{code}   ·   {manager.label(cat)}  /  {manager.label(cat, sub)}"

    def shutdown(self, *_):
        self.timer.stop()
        if self.session:
            self.session.close()
            self.session = None
        self.remaining = None
        self.items = []
        self.table.setRowCount(0)

    def busy(self, running):
        self.running = running
        self.generate.setEnabled(not running)
        self.selection.setEnabled(not running)
        self.more.setEnabled(not running and bool(self.remaining))
        self.cancel.setVisible(running)
        self.meter.setVisible(running)
        self.meter.setRange(0, 0)
        self.buttons()

    def history(self):
        try:
            self.previous = local_ucs.latest(self.w.db.conn)
        except sqlite3.Error:
            self.previous = None
        self.buttons()

    def ready(self):
        if not self.valid():
            self.reject()
            return False
        if self.w._work.scanning(self.w.db.path):
            self.status.setText(label("请等当前库扫描完成再操作。", "Wait until scanning finishes."))
            return False
        return True

    def ask(self, text):
        q = QMessageBox(QMessageBox.Question, self.windowTitle(), text, QMessageBox.Yes | QMessageBox.No, self)
        q.setTextFormat(Qt.PlainText)
        q.setDefaultButton(QMessageBox.No)
        return q.exec() == QMessageBox.Yes and self.ready()

    def begin(self, forward=False):
        if self.running or not self.ready():
            return
        if self.checked() and not self.ask(label("放弃本批尚未保存的勾选项？", "Discard checked, unsaved choices?")):
            return
        try:
            request = scope_request(self.w, self.text, self.selection.isChecked()) if not forward else None
        except ValueError:
            self.status.setText(label("请先在主列表选中素材。", "Select files in the main list first."))
            return
        if not forward:
            self.remaining = None
        self.populate([])
        self.busy(True)
        self.status.setText(label("正在读取未分类素材…", "Reading unclassified files…"))
        self.session.submit(request, remaining=self.remaining)

    def cancel_job(self):
        self.session.stop()
        self.busy(False)
        self.status.setText(label("已取消，未保存分类。", "Cancelled. No labels saved."))

    def poll(self):
        if not self.valid():
            self.reject()
            return
        if not self.running:
            return
        while self.session:
            try:
                serial, event, data = self.session.events.get_nowait()
            except queue.Empty:
                break
            if serial != self.session.serial:
                continue
            if event == "ucs":
                items, n, self.remaining = data
                self.populate(items)
                text = label("本批未分类 {} 条 · 跳过 {} 条 · 后续还有 {} 条", "{} unclassified · {} skipped · {} remaining")
                if n > len(items):
                    text += label(" · 请检查音频、标签或重新扫描。", " · Check audio and tags or rescan.")
                self.status.setText(text.format(len(items), n - len(items), len(self.remaining)) if n else
                                    label("当前范围没有缺少 UCS 的文件。", "No unclassified files in this scope."))
            else:
                self.status.setText(label("无法读取当前音效库。", "Cannot read the current library."))
            self.busy(False)
            break

    def populate(self, items, choices=None):
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        self.items = items
        self.table.setRowCount(len(items))
        for row, item in enumerate(items):
            cell = QTableWidgetItem(os.path.basename(item.asset.path))
            cell.setToolTip(item.asset.path)
            cell.setFlags(cell.flags() | Qt.ItemIsUserCheckable)
            cell.setCheckState(Qt.Unchecked)
            self.table.setItem(row, 0, cell)
            field = QTableWidgetItem(label("待选择", "Not assigned"))
            self.table.setItem(row, 1, field)
            if choices and choices.get(item.asset.path):
                self.select(row, choices[item.asset.path])
        self.table.blockSignals(False)
        if items:
            self.table.selectRow(0)
        self.current()
        self.buttons()

    def current(self):
        row = self.table.currentRow()
        valid = 0 <= row < len(self.items)
        self.listen.setEnabled(valid)
        self.manual.setEnabled(valid)
        self.replace.setEnabled(valid)
        self.manual.setCurrentIndex(-1)
        self.path.setText(self.items[row].asset.path if valid else "")

    def select(self, row, entry):
        field = self.table.item(row, 1)
        field.setText(self.display(entry))
        field.setToolTip(field.text())
        field.setData(Qt.UserRole, entry)
        self.buttons()

    def set_choice(self):
        row = self.table.currentRow()
        index = self.manual.findText(self.manual.currentText())
        if index < 0 or row < 0:
            self.status.setText(label("请从匹配列表中选定一个分类。", "Choose a category from the matching list."))
            return
        self.select(row, self.catalog[index])
        self.status.setText(label("已选择分类。请勾选要保存的素材。", "Label selected. Check the files to save."))

    def play(self):
        row = self.table.currentRow()
        if row < 0 or not self.valid():
            return
        item = self.items[row]
        if not item.current() or not self.w.db.get_by_path(item.asset.path):
            self.status.setText(label("原文件已变化或移出库，请刷新。", "Source changed or removed. Refresh first."))
            return
        self.w._audition.play_source(item.asset.path, item.asset.library, autoplay=True)

    def checked(self):
        return [r for r in range(self.table.rowCount()) if self.table.item(r, 0).checkState() == Qt.Checked]

    def buttons(self):
        count = len(self.checked())
        total = len(self.items)
        self.count.setText(label("已选 {} / {}", "Checked {} / {}").format(count, total))
        self.choose.setEnabled(total > 0)
        self.choose.setText(label("清空勾选", "Uncheck all") if total and count == total else label("全选本批", "Check batch"))
        ready = all(self.table.item(r, 1).data(Qt.UserRole) for r in self.checked())
        self.save.setEnabled(count > 0 and ready and not self.running)
        self.undo.setEnabled(bool(getattr(self, "previous", None)) and not self.running)

    def toggle(self):
        flag = Qt.Unchecked if len(self.checked()) == len(self.items) else Qt.Checked
        self.table.blockSignals(True)
        for row in range(len(self.items)):
            self.table.item(row, 0).setCheckState(flag)
        self.table.blockSignals(False)
        self.buttons()

    def refresh(self):
        self.history()
        self.w.ucsBrowser.refresh_library()
        self.w._refresh()

    def apply(self):
        checked = self.checked()
        if not checked or not self.ready():
            return
        text = label("将勾选的 {} 条分类存入“{}”本地库？\n原始音频不变，可按批次撤销。",
                     "Save {} selected labels to the local library “{}”?\nAudio is unchanged. You can undo this batch.")
        if not self.ask(text.format(len(checked), self.w._lib_name)):
            return
        choices = {item.asset.path: self.table.item(r, 1).data(Qt.UserRole) for r, item in enumerate(self.items)}
        decisions = [(self.items[r], choices[self.items[r].asset.path]) for r in checked]
        try:
            saved = local_ucs.confirm(self.w.db, decisions, self.catalog, METADATA_VERSION)
        except sqlite3.Error:
            self.status.setText(label("库正忙或无法写入，本批未保存。", "Library busy or unavailable. Batch not saved."))
            return
        self.populate([item for item in self.items if item.asset.path not in saved], choices)
        if saved:
            self.refresh()
        text = label("已保存 {} 条。", "Saved {}.").format(len(saved))
        if len(saved) != len(checked):
            text += label(" 已跳过 {} 条，请检查标签、源文件变化或重新扫描。", " Skipped {}. Check tags and sources or rescan.").format(len(checked) - len(saved))
        self.status.setText(text)

    def restore(self):
        if not self.ready():
            return
        self.history()
        expected = self.previous
        if not expected:
            return
        text = label("撤销“{}”库最近一批的 {} 条分类？\n包括 {}。范围是整个库，后续改过的分类会保留。",
                     "Undo the last {} library batch of {} labels?\nIncludes {}. Applies library-wide. Later edits stay intact.")
        if not self.ask(text.format(self.w._lib_name, expected[1], expected[2])):
            return
        try:
            count = local_ucs.undo(self.w.db.conn, expected)
        except sqlite3.Error:
            self.status.setText(label("无法撤销，请检查库的写入状态。", "Cannot undo. Check library access."))
            return
        self.refresh()
        self.status.setText(label("已撤销 {} 条。请刷新未分类列表。", "Undid {}. Refresh the list to review.").format(count)
                            if count else label("该批已变化，请重新核对。", "Batch changed. Please check again."))
