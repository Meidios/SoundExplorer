"""Bilingual term search over a live, bounded library scope."""

import os
import queue
from dataclasses import replace

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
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

from soundexplorer_core.events import RegionSettings
from soundexplorer_core.terms import interpret
from soundexplorer_services.search import SearchRequest
from soundexplorer_services.term_search import Session

from .i18n import is_chinese


def label(zh, en):
    return zh if is_chinese() else en


def scope_request(w, text, selected_only):
    if w._active_tab.candidates is not None:
        raise ValueError("Fixed candidate tab")
    cid = w._collection_filter
    paths = None if cid is None else tuple(w.coldb.get_collection_paths(cid))
    if selected_only:
        selected = w.tbl.get_selected_paths()
        if not selected:
            raise ValueError("Empty selection")
        allowed = set(paths) if paths is not None else None
        paths = tuple(p for p in selected if allowed is None or p in allowed)
    return SearchRequest(databases=tuple(w._databases()), text=text,
                         folder=w._folder_filter if cid is None else "", collection=paths,
                         filters=w._filters, favorites=frozenset(w._marked_paths) if w._show_marked_only else None,
                         workspace=w.coldb.path, region_settings=RegionSettings.from_config(w._settings),
                         take_cache=w._wave_store.take_cache)


def show_local(window):
    dialog = getattr(window, "local_search", None)
    if dialog is None:
        dialog = window.local_search = LocalSearch(window)
    if not dialog.isVisible():
        dialog.open_scope()
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    dialog.query.setFocus()


class LocalSearch(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.w = window
        self.session = None
        self.hits = []
        self.scope = None
        self.running = ""
        self.setWindowTitle(label("中英术语检索", "Bilingual term search"))
        self.resize(860, 552)
        self.setMinimumWidth(690)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        def row(*widgets):
            line = QHBoxLayout()
            for item in widgets:
                line.addWidget(item, 1 if isinstance(item, (QLineEdit, QLabel, QProgressBar)) else 0)
            layout.addLayout(line)

        def combo(options):
            field = QComboBox()
            for key, cn, en in options:
                field.addItem(label(cn, en), key)
            return field

        def button(zh, en, action):
            b = QPushButton(label(zh, en))
            b.setAutoDefault(False)
            b.clicked.connect(action)
            return b

        self.source = QLabel()
        self.source.setWordWrap(True)
        layout.addWidget(self.source)
        self.filter = QLineEdit()
        self.filter.setMaxLength(500)
        self.filter.setPlaceholderText(label("可选硬筛选，例如 name:impact tag:steel dur:<2s",
                                             "Optional filters, e.g. name:impact tag:steel dur:<2s"))
        self.selection = button("仅选中项", "Selected only", self.invalidate)
        self.selection.setCheckable(True)
        self.review = button("UCS 批量标注…", "Batch tag UCS…", self.review_ucs)
        row(self.filter, self.selection, self.review)
        self.query = QLineEdit()
        self.query.setMaxLength(500)
        self.query.setClearButtonEnabled(True)
        self.query.setPlaceholderText(label("描述声音，例如 空心木块敲击，排除鸟叫", "Describe a sound, e.g. hollow wooden knock"))
        self.find = button("搜索", "Search", self.find_text)
        self.find.setDefault(True)
        row(self.query, self.find)
        self.sense = combo([("auto", "Attack · 自动宽搜", "Attack · Auto"),
                            ("onset", "音头 / 起音", "Onset"), ("time", "启动时间", "Attack time"),
                            ("combat", "攻击音效", "Combat")])
        self.prompt = QLineEdit()
        self.prompt.setMaxLength(500)
        self.prompt.setPlaceholderText(label("本地英文提示，可自行修订", "Editable English prompt"))
        self.avoid = QLineEdit()
        self.avoid.setMaxLength(500)
        self.avoid.setPlaceholderText(label("降权", "Downrank"))
        self.avoid.setMaximumWidth(170)
        row(self.sense, self.prompt, self.avoid)
        self.explanation = QLabel()
        self.explanation.setWordWrap(True)
        layout.addWidget(self.explanation)
        self.listen = button("试听", "Play", lambda: self.play(True))
        self.reveal = button("定位原音", "Show original", lambda: self.play(False))
        self.stop_audio = button("停止试听", "Stop audio", self.w._stop)
        row(self.listen, self.reveal, self.stop_audio)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels([label("素材", "Sound"), label("音效库", "Library"),
                                              label("匹配字段", "Matched fields"), label("排序", "Ranking")])
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.setColumnWidth(1, 164)
        self.table.setColumnWidth(2, 160)
        self.table.setColumnWidth(3, 112)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.cellDoubleClicked.connect(lambda *_: self.play(True))
        layout.addWidget(self.table, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)
        self.meter = QProgressBar()
        self.meter.setTextVisible(False)
        self.meter.setValue(0)
        self.cancel = button("取消", "Cancel", self.cancel_job)
        row(self.meter, self.cancel)
        self.timer = QTimer(self, interval=100)
        self.timer.timeout.connect(self.poll)
        self.query.textChanged.connect(self.translate)
        self.sense.currentIndexChanged.connect(self.translate)
        self.filter.textChanged.connect(self.invalidate)
        self.prompt.textEdited.connect(self.invalidate)
        self.avoid.textEdited.connect(self.invalidate)
        self.finished.connect(self.shutdown)
        self.source.setTextFormat(Qt.PlainText)
        self.explanation.setTextFormat(Qt.PlainText)

    def stamp(self):
        w = self.w
        return (id(w._active_tab), w._search.generation, w._lib_name, w._folder_filter,
                w._collection_filter, w._filters, w._show_marked_only,
                tuple(w._databases()) if w._active_tab.authorized_only else ())

    def open_scope(self):
        self.session = Session()
        self.scope = self.stamp()
        text = self.w.inp.text().strip()
        hard = any(token.startswith(("name:", "tag:", "dur:", "rate:", "fmt:", "#", "@")) for token in text.lower().split())
        self.filter.setText(text if hard else "")
        self.selection.setChecked(False)
        self.query.setText("" if hard else text)
        self.translate()
        self.source.setText(label("范围 · ", "Scope · ") + (self.w._folder_filter or
                            (label("当前集合", "Current collection") if self.w._collection_filter is not None
                             else self.w._lib_name if len(self.w._databases()) == 1 else label("多个库", "Libraries"))))
        self.status.setText(label("沿用库、文件夹、集合和高级筛选。匹配文件名、描述和标签。",
                                  "Uses library, folder, collection and advanced filters. Matches names, descriptions and tags."))
        self.timer.start()

    def shutdown(self, *_):
        self.timer.stop()
        if self.session:
            self.session.close()
            self.session = None
        self.clear_hits()

    def translate(self, *_):
        self.invalidate()
        auto = interpret(self.query.text())
        has_attack = bool(auto.sense) and "attack" in self.query.text().lower()
        self.sense.setVisible(has_attack)
        self.parsed = interpret(self.query.text(), self.sense.currentData()) if has_attack else auto
        self.prompt.setText(self.parsed.positive)
        self.avoid.setText(self.parsed.negative)
        text = {
            "broad": label("Attack 宽搜包括音头、启动时间、攻击音效。可手动指定侧重点。", "Attack includes onset, time and combat."),
            "time": label("启动时间优先匹配术语。声音无法确定压缩器参数。", "Parameter terms take priority. Audio cannot prove a setting."),
            "onset": label("优先找音头与起音。", "Prioritize onset and transient."),
            "combat": label("优先找攻击动作与战斗音效。", "Prioritize combat effects."),
        }.get(self.parsed.sense, label("英文提示可编辑。排除词会降低相关结果的排名。",
                                       "Edit the prompt to refine your search. Exclusions lower the rank."))
        if self.parsed.unknown:
            text += label("  未翻译 · ", "  Untranslated · ") + self.parsed.unknown[:55]
        self.explanation.setText(text)

    def clear_hits(self):
        self.hits.clear()
        self.table.setRowCount(0)

    def invalidate(self, *_):
        if not self.session:
            return
        self.cancel_job()
        self.clear_hits()
        self.meter.setValue(0)
        self.status.setText(label("可修改英文关键词和降权词。", "Edit keywords and downrank terms."))

    def cancel_job(self):
        if self.session:
            self.session.stop()
        if self.running:
            self.status.setText(label("已取消。", "Cancelled."))
        self.busy("")

    def busy(self, action):
        self.running = action
        self.cancel.setEnabled(bool(action))
        self.meter.setRange(0, 0 if action else 100)

    def review_ucs(self):
        from .ucs_review import show_review

        show_review(self.w, self)

    def request(self):
        return scope_request(self.w, self.filter.text().strip(), self.selection.isChecked())

    def find_text(self):
        prompt = replace(self.parsed, positive=self.prompt.text().strip(), negative=self.avoid.text().strip())
        if prompt.positive != self.parsed.positive:
            prompt = replace(interpret(prompt.positive), negative=prompt.negative)
        if not prompt.positive and not prompt.unknown:
            self.status.setText(label("请输入已收录术语，或补充英文提示。", "Use a known term or add an English prompt."))
            return
        if not self.session or self.scope != self.stamp():
            return
        try:
            request = self.request()
        except ValueError:
            self.status.setText(label("请切换到普通素材库标签页，或检查选中项。", "Use a library tab and check the selection."))
            return
        self.clear_hits()
        self.busy("terms")
        self.status.setText(label("正在匹配名称与标签…", "Matching names and tags…"))
        self.session.submit(request, prompt=prompt)

    def poll(self):
        if self.w._closing or self.scope != self.stamp():
            self.reject()
            return
        while self.session:
            try:
                serial, event, data = self.session.events.get_nowait()
            except queue.Empty:
                break
            if serial != self.session.serial:
                continue
            self.busy("")
            if event == "error":
                self.status.setText(label("无法读取当前范围，请检查音效库。", "Cannot read scope. Check the library."))
            elif event == "hits":
                self.hits, total = data
                self.meter.setRange(0, max(total, 1))
                self.meter.setValue(max(total, 1))
                self.populate()
                text = label("返回 {} 条 · 已检索 {} 个文件 · 最多显示 200 条", "{} results · {} files searched · up to 200 shown")
                self.status.setText(text.format(len(self.hits), total))

    def populate(self):
        self.table.setRowCount(len(self.hits))
        for row, hit in enumerate(self.hits):
            why = []
            if hit.name_score:
                why.append(label("名称", "Name"))
            if hit.tag_score:
                why.append(label("描述或标签", "Description/tag"))
            rank = label("已降权", "Downranked") if hit.penalty else "—"
            library = os.path.splitext(os.path.basename(hit.asset.library))[0].removeprefix("lib_")
            for col, value in enumerate((os.path.basename(hit.asset.path), library, " · ".join(why), rank)):
                cell = QTableWidgetItem(value)
                cell.setToolTip(hit.asset.path if col == 0 else value)
                self.table.setItem(row, col, cell)
        if self.hits:
            self.table.selectRow(0)

    def play(self, match):
        row = self.table.currentRow()
        if not 0 <= row < len(self.hits) or self.scope != self.stamp():
            return
        hit = self.hits[row]
        if hit.asset.library not in self.w._databases() or not hit.current():
            self.clear_hits()
            self.status.setText(label("源文件或权限已经改变，请重新搜索。", "Source or scope changed. Search again."))
            return
        self.w._audition.play_source(hit.asset.path, hit.asset.library, autoplay=match)
