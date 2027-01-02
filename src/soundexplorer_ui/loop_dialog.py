"""A modeless, library-scoped second pass over Loop takes."""

import os
import sqlite3
from pathlib import Path
from threading import Event

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from soundexplorer_services import loop_index

from .i18n import is_chinese
from .local_search import label


class LoopJob(QThread):
    progress = Signal(dict)

    def __init__(self, dialog, query):
        super().__init__(dialog)
        self.database = dialog.database
        self.cfg = dict(dialog.w._settings)
        self.query = query
        self.folder = dialog.folder
        self.loops_only = dialog.only.isChecked()
        self.paused = dialog.w._work.loop_io_pause
        self.stop = Event()
        self.error = ""
        self.hits = []

    def cancel(self, discard=False):
        if discard:
            self.stop.discard = True
        self.stop.set()

    def run(self):
        try:
            if self.query is None:
                loop_index.analyze(self.database, self.cfg, self.folder, self.loops_only,
                                   self.stop, self.paused, self.progress.emit)
            else:
                self.hits = loop_index.search([self.database], self.cfg, self.query, self.stop,
                                              folder=self.folder, limit=201)
        except Exception as exc:
            if not self.stop.is_set() or self.query is None:
                self.error = str(exc) or type(exc).__name__


def open_loops(window):
    dialog = getattr(window, "loop_dialog", None)
    if dialog is None:
        dialog = window.loop_dialog = LoopDialog(window)
    if not dialog.job:
        dialog.restore()
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()


class LoopDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.w = window
        self.job = None
        self.hits = []
        self.saved = {}
        self.folder = ""
        self.database = ""
        self.setWindowTitle(label("Loop 二次分析与切片检索", "Loop analysis and take search"))
        self.resize(780, 550)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        def row(*widgets):
            line = QHBoxLayout()
            for widget in widgets:
                line.addWidget(widget)
            layout.addLayout(line)

        def btn(zh, en, action):
            widget = QPushButton(label(zh, en))
            widget.setAutoDefault(False)
            widget.clicked.connect(lambda: action())
            return widget

        self.scope = QLabel()
        self.scope.setWordWrap(True)
        self.scope.setTextFormat(Qt.PlainText)
        layout.addWidget(self.scope)
        self.only = QCheckBox(label("只分析文件名或元数据含 Loop、BPM 或「循环」的文件",
                                    "Only filenames or metadata with Loop, BPM or 循环"))
        self.only.setChecked(True)
        self.only.setToolTip(label("取消勾选可分析当前范围全部素材，适合文件名没有 Loop 标记的采样。",
                                   "Uncheck to include all files in scope, including unnamed loops."))
        self.use_current = btn("使用当前文件夹", "Use current folder", self.current_scope)
        row(self.only, self.use_current)
        self.location = QLineEdit()
        self.location.setReadOnly(True)
        self.location.setFocusPolicy(Qt.ClickFocus)
        self.browse = btn("选择索引位置", "Index folder", self.choose_folder)
        row(self.location, self.browse)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(9)
        layout.addWidget(self.bar)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)
        self.start = btn("开始分析", "Start", self.begin)
        self.pause = btn("暂停", "Pause", lambda: self.stop(False))
        self.cancel = btn("取消本轮", "Cancel pass", lambda: self.stop(True))
        row(self.start, self.pause, self.cancel)
        note = QLabel(label("逐个文件保存，继续时跳过未变化的文件。取消保留已完成的切片和标签。关闭此窗口可在后台继续。",
                            "Completed files are kept on cancel and skipped on resume. Close this panel to run in the background."))
        note.setWordWrap(True)
        layout.addWidget(note)
        self.query = QLineEdit()
        self.query.setPlaceholderText(label("按文件名或标签找切片，如 短音 明亮、偏暗、长音", "Filter by name or tags, e.g. short bright, dark, long"))
        self.find = btn("查找切片", "Find takes", self.lookup)
        self.query.returnPressed.connect(self.lookup)
        row(self.query, self.find)
        self.table = QTableWidget(0, 4)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.verticalHeader().hide()
        self.table.setHorizontalHeaderLabels([label("文件名", "File"), label("起止时间（秒）", "Range (s)"),
                                              label("采样率", "Rate"), label("切片标签", "Take tags")])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.setColumnWidth(1, 155)
        self.table.setColumnWidth(2, 85)
        self.table.setColumnWidth(3, 195)
        self.table.cellDoubleClicked.connect(lambda *_: self.play(True))
        layout.addWidget(self.table, 1)
        self.count = QLabel()
        row(self.count, btn("试听切片", "Play take", lambda: self.play(True)),
            btn("播放整段", "Play full", lambda: self.play(False)), btn("停止", "Stop", window._stop))
        self.timer = QTimer(self, interval=400)
        self.timer.timeout.connect(self.controls)
        self.timer.start()

    def current_scope(self):
        if self.job:
            return
        self.folder = str(self.w._folder_filter or "")
        self.hits = []
        self.table.setRowCount(0)
        self.count.clear()
        self.saved = {}
        self.update_scope()
        self.update_state({})

    def update_scope(self):
        self.scope.setText(self.w._lib_name + "   /   " + (self.folder or label("整个音效库", "Entire library")))

    def restore(self):
        self.database = self.w.db.path
        self.current_scope()
        self.location.clear()
        try:
            self.location.setText(str(loop_index.root(self.w._settings)))
            self.location.setCursorPosition(0)
            self.location.setToolTip(self.location.text())
            task = loop_index.status(self.database, self.w._settings)
            if task:
                if task["state"] in ("running", "paused"):
                    task["state"] = "paused"
                    self.folder = task["folder"]
                    self.only.setChecked(task["loops_only"])
                    self.update_scope()
                self.update_state(task)
        except (ValueError, OSError, sqlite3.Error, KeyError):
            self.status.setText(label("索引不可用，请重新选择非 C 盘位置。", "Index unavailable. Choose a different location."))
        self.controls()

    def choose_folder(self):
        path = QFileDialog.getExistingDirectory(self, self.windowTitle(), self.location.text())
        if not path:
            return
        cfg = dict(self.w._settings, loop_index_dir=path)
        try:
            loop_index.root(cfg)
            if not os.access(path, os.W_OK) or not self.w._lifecycle._preferences.save_config(cfg):
                raise ValueError
        except (ValueError, OSError):
            self.status.setText(label("请选择 C 盘以外的可写目录。", "Choose a writable directory outside C:."))
            return
        self.w._settings.update(loop_index_dir=path)
        self.restore()

    def controls(self):
        if self.w._closing:
            return
        if self.database != self.w.db.path:
            if self.job:
                self.stop(False)
            else:
                self.restore()
            return
        busy = self.job is not None
        active = busy and self.job.query is None and not self.job.stop.is_set()
        resume = self.saved.get("state") == "paused"
        self.only.setEnabled(not busy and not resume)
        self.use_current.setEnabled(not busy and not resume)
        self.browse.setEnabled(not busy)
        self.find.setEnabled(not busy)
        self.start.setEnabled(not busy)
        self.start.setText(label("继续分析", "Resume") if resume else label("开始分析", "Start analysis"))
        self.pause.setEnabled(active)
        self.cancel.setEnabled(active or (not busy and resume))
        if active:
            waiting = self.job.paused.is_set()
            self.pause.setText(label("暂停 · 正在让试听优先", "Pause · audition priority") if waiting else label("暂停", "Pause"))
        else:
            self.pause.setText(label("暂停", "Pause"))

    def begin(self):
        if self.job or self.database != self.w.db.path:
            return
        if self.w._work.scanning(self.database):
            self.status.setText(label("正在扫描目录，请在首次扫描结束后开始。", "Wait for the initial folder scan."))
            return
        try:
            directory = loop_index.root(self.w._settings)
            if self.w._settings.get("loop_index_dir") != str(directory):
                cfg = dict(self.w._settings, loop_index_dir=str(directory))
                if not self.w._lifecycle._preferences.save_config(cfg):
                    raise ValueError
                self.w._settings.update(loop_index_dir=str(directory))
        except (ValueError, OSError):
            self.status.setText(label("请先选择可写的索引位置。", "Choose a writable index folder."))
            return
        self.launch(None)

    def launch(self, query):
        job = self.job = self.w._work.loop_job = LoopJob(self, query)
        job.progress.connect(self.update_state)
        job.finished.connect(self.finished_job)
        self.controls()
        self.w._work.update_pauses()
        job.start(QThread.LowPriority)

    def lookup(self):
        if not self.job and self.database == self.w.db.path:
            self.count.setText(label("查找中…", "Searching…"))
            self.launch(self.query.text().strip())

    def stop(self, discard):
        if self.job:
            self.job.cancel(discard)
            self.status.setText(label("正在保存进度…", "Saving progress…"))
        elif discard and self.saved.get("state") == "paused":
            try:
                loop_index.cancel_paused(self.database, self.w._settings)
            except (OSError, sqlite3.Error, ValueError):
                self.status.setText(label("无法保存任务状态。", "Cannot save task state."))
                return
            self.update_state(dict(self.saved, state="cancelled"))
        self.controls()

    def update_state(self, state):
        self.saved = state
        total, done = state.get("total", 0), state.get("done", 0)
        phase = state.get("state", "")
        caption = {"running": label("分析中", "Analyzing"), "complete": label("已完成", "Completed"),
                   "paused": label("已暂停", "Paused"), "cancelled": label("已取消", "Cancelled")}
        self.bar.setRange(0, total or int(phase != "running"))
        self.bar.setValue(done)
        self.bar.setAccessibleName(label("切片分析进度", "Take analysis progress"))
        if not state:
            self.status.setText(label("尚未开始。本地生成切片标签，原始音频和手动标注不变。", "Ready. Source audio and manual tags stay unchanged."))
        else:
            percent = f"{100*done/total:.1f}%" if total else ""
            if phase == "complete" and not total:
                self.status.setText(label("没有匹配的文件。可取消上方勾选，分析当前范围全部文件。",
                                          "No matching files. Uncheck the Loop filter to include all files in scope."))
            else:
                self.status.setText(f"{caption[phase]}   {percent}     {done:,} / {total:,}     " +
                                    label("切片", "Takes") + f" {state['slices']:,}     " +
                                    label("复用", "Reused") + f" {state['reused']:,}     " +
                                    label("失败", "Failed") + f" {state['failed']:,}")
        text = label("Loop 二次分析", "Analyze loops")
        if phase == "running":
            text = "Loop " + (f"{100*done//total}%" if total else "…")
        elif phase == "paused":
            text = label("Loop 已暂停", "Loops paused")
        self.w.bLoops.setText(text)

    def finished_job(self):
        job = self.job
        self.job = self.w._work.loop_job = None
        job.deleteLater()
        if self.w._closing:
            return
        self.w._work.update_pauses()
        if self.database != self.w.db.path:
            self.restore()
            return
        if job.error:
            self.restore()
            self.status.setText(label("索引操作失败，请核对存储位置和权限。", "Index operation failed. Check location and access. ") + job.error)
        elif job.query is not None:
            self.populate(job.hits)
        elif self.isVisible() and self.saved.get("state") == "complete":
            self.lookup()
        self.controls()

    def populate(self, hits):
        self.hits = hits[:200]
        self.table.setRowCount(len(self.hits))
        for n, h in enumerate(self.hits):
            rate = h["rate"]
            tags = h["tags"].split()
            tags = tags[len(tags)//2:] if is_chinese() else tags[:len(tags)//2]
            fields = [Path(h["path"]).name, f"{h['start']/rate:.3f} – {h['end']/rate:.3f}",
                      str(rate), " · ".join(tags)]
            for j, field in enumerate(fields):
                item = QTableWidgetItem(field)
                item.setToolTip(h["path"] + f"\n[{h['start']}, {h['end']})")
                self.table.setItem(n, j, item)
        self.count.setText(label("前 200 条", "First 200") if len(hits)>200 else
                           label(f"{len(hits)} 个切片", f"{len(hits)} takes"))
        if self.hits:
            self.table.selectRow(0)

    def play(self, part):
        n = self.table.currentRow()
        if self.database != self.w.db.path or not 0 <= n < len(self.hits):
            return
        h = self.hits[n]
        row = self.w.db.conn.execute("SELECT source_size,mtime_ns FROM files WHERE path=? AND is_missing=0",
                                     (h["path"],)).fetchone()
        if (not row or row[0] not in (None, 0, h["size"]) or row[1] not in (None, 0, h["stamp"])
                or not loop_index.current(h["path"], h["size"], h["stamp"])):
            self.count.setText(label("音频已改变，请重新扫描。", "Source changed. Rescan."))
            return
        take = dict(h, processing={"bands": [], "channel": 0}, speed=1., gain=0., reverse=False)
        if not part:
            self.w.bTake.setChecked(False)
        self.w._audition.play_source(h["path"], self.database, take=take if part else None, autoplay=True)
