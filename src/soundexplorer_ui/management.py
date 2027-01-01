"""Library maintenance, personal metadata and live collections."""
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from soundexplorer_core.maintenance import audit, duplicate_groups, relocate, remap, snapshot
from soundexplorer_core.safety import write_object
from soundexplorer_core.storage import normalize_path
from soundexplorer_core.studio import recording

from .batch import run_job
from .i18n import add_options, tr
from .tabs import TabState


def annotate(w, paths):
    dialog = QDialog(w)
    dialog.setWindowTitle(tr("Personal tags and rating · {0:,} files", len(paths)))
    dialog.resize(420, 210)
    form = QFormLayout(dialog)
    rating, color, visibility = QComboBox(), QComboBox(), QComboBox()
    tags = QLineEdit()
    tags.setPlaceholderText(tr("Keep existing tags"))
    clear = QCheckBox(tr("Clear tags"))
    clear.toggled.connect(tags.setDisabled)
    for control, label, choices in (
        (rating, tr("Rating"), [tr("Unrated"), "1", "2", "3", "4", "5"]),
        (color, tr("Color"), ["None", "Red", "Orange", "Yellow", "Green", "Blue", "Purple"]),
        (visibility, tr("Visibility"), [tr("Visible"), tr("Hidden")]),
    ):
        add_options(control, ["Keep", *choices])
        form.addRow(label, control)
    form.addRow(tr("Personal tags"), tags)
    form.addRow("", clear)
    if len(paths) == 1:
        row = w.studio.conn.execute("SELECT rating,color,tags,hidden FROM notes WHERE path=?",
                                    (normalize_path(paths[0]),)).fetchone()
        if row:
            rating.setCurrentIndex(row[0] + 1)
            color.setCurrentIndex(color.findData(row[1] or "None"))
            tags.setText(row[2])
            visibility.setCurrentIndex(row[3] + 1)
    bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
    bb.accepted.connect(dialog.accept)
    bb.rejected.connect(dialog.reject)
    form.addRow(bb)
    if dialog.exec():
        w.studio.annotate(paths, rating.currentIndex() - 1 if rating.currentIndex() else None,
                          ("" if color.currentIndex() == 1 else color.currentData()) if color.currentIndex() else None,
                          "" if clear.isChecked() else tags.text().strip() or None,
                          visibility.currentIndex() - 1 if visibility.currentIndex() else None)
        w._refresh()


class SmartCollections(QDialog):
    def __init__(self, w):
        super().__init__(w)
        self.w = w
        self.setWindowTitle(tr("Smart collections"))
        self.resize(550, 240)
        form = QFormLayout(self)
        self.queries = w.studio.queries()
        self.items = QComboBox()
        self.items.addItems([tr("Current search"), *self.queries])
        self.name = QLineEdit()
        self.query = QLineEdit()
        self.scope = QLabel()
        self.scope.setWordWrap(True)
        form.addRow(tr("Start from"), self.items)
        form.addRow(tr("Name"), self.name)
        form.addRow(tr("Query"), self.query)
        form.addRow(tr("Scope"), self.scope)
        hints = QLabel("rating:>=4   color:Red   personal:foley   hidden:yes\n"
                       "added:7d   heard:no   used:no   missing:ucs   missing:keywords")
        hints.setTextFormat(Qt.PlainText)
        form.addRow(hints)
        buttons = QHBoxLayout()
        form.addRow(buttons)
        for text, slot in ((tr("Save"), self.save), (tr("Open"), self.open_query), (tr("Remove"), self.remove)):
            button = QPushButton(text)
            button.clicked.connect(slot)
            buttons.addWidget(button)
        self.items.currentIndexChanged.connect(self.load)
        self.load()

    def load(self):
        self.w._capture_tab()
        name = self.items.currentText() if self.items.currentIndex() else ""
        self.state = TabState.restore(self.queries[name] if name else self.w._active_tab.serialize())
        self.name.setText(name)
        self.query.setText(self.state.search_text)
        scope = self.state.library_scope
        sources = self.state.lib_name if scope is None else ", ".join(scope) or tr("All databases")
        if self.state.collection_id is not None:
            sources = tr("Collection {0}", self.state.collection_id)
        self.scope.setText(sources + (" · " + self.state.folder_filter if self.state.folder_filter else ""))

    def save(self):
        name = self.name.text().strip()
        if not name:
            self.name.setFocus()
            return
        if name in self.queries and QMessageBox.question(self, tr("Smart collections"), tr("Replace {0}?", name)) != QMessageBox.Yes:
            return
        data = self.state.serialize()
        data.update(label=name, custom_label=True, search_text=self.query.text().strip(), selected_paths=[],
                    current_path=None, scroll=0)
        self.w.studio.save_query(name, data)
        if name not in self.queries:
            self.items.addItem(name)
        self.queries[name] = data
        self.items.setCurrentIndex(list(self.queries).index(name) + 1)

    def open_query(self):
        tab = self.state
        if tab.lib_name not in self.w.dbmgr.list_libs():
            QMessageBox.warning(self, tr("Smart collections"), tr("The original library is unavailable."))
            return
        self.w._add_tab(self.name.text().strip() or tr("Smart collection"), lib_name=tab.lib_name,
                        folder_filter=tab.folder_filter, collection_id=tab.collection_id,
                        search_text=self.query.text().strip(), filters=tab.filters, marked=tab.marked,
                        library_scope=tab.library_scope, authorized_only=tab.authorized_only, custom_label=True,
                        reference=tab.reference, reference_bounds=tab.reference_bounds, external=tab.external_reference)
        self.accept()

    def remove(self):
        name = self.items.currentText()
        if self.items.currentIndex() and QMessageBox.question(self, tr("Smart collections"), tr("Remove {0}?", name)) == QMessageBox.Yes:
            with self.w.studio.conn:
                self.w.studio.conn.execute("DELETE FROM smart_queries WHERE name=?", (name,))
            self.queries.pop(name)
            self.items.removeItem(self.items.currentIndex())


class Maintenance(QDialog):
    def __init__(self, w):
        super().__init__(w)
        self.w = w
        self.database = w.db.path
        self.setWindowTitle(tr("Library maintenance · ") + w._lib_name)
        self.resize(970, 570)
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        layout.addLayout(top)
        self.mode = QComboBox()
        self.mode.addItems([tr("Identical files"), tr("Matching PCM"), tr("Similar candidates")])
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.PlainText)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Filter by file, project or status"))
        self.search.textChanged.connect(self.filter)
        self.table = QTableWidget()
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.doubleClicked.connect(self.play)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.summary)
        layout.addWidget(self.search)
        layout.addWidget(self.table)
        self._failures = None
        self.failure_controls = QHBoxLayout()
        layout.addLayout(self.failure_controls)
        self.previous_page = QPushButton(tr("Previous page"))
        self.next_page = QPushButton(tr("Next page"))
        self.export_button = QPushButton(tr("Export failures…"))
        self.retry_button = QPushButton(tr("Retry selected"))
        for button, callback in (
            (self.previous_page, lambda: self.failure_page(self._offset - 500)),
            (self.next_page, lambda: self.failure_page(self._offset + 500)),
            (self.export_button, self.export_failures),
            (self.retry_button, self.retry_failures),
        ):
            button.setAutoDefault(False)
            button.clicked.connect(callback)
            self.failure_controls.addWidget(button)
        self.table.itemSelectionChanged.connect(self._update_retry)
        actions, controls = QHBoxLayout(), QHBoxLayout()
        layout.addLayout(actions)
        layout.addLayout(controls)
        self.watch = QCheckBox(tr("Monitor this library while active · every minute"))
        self.watch.setChecked(self.database in w._settings.get("watched_databases", []))
        self.watch.toggled.connect(self.toggle)
        for row, text, slot in (
            (top, tr("Usage history"), self.history), (top, tr("Check library"), self.check),
            (top, tr("Failed files"), self.failures),
            (top, tr("Find duplicates in search scope"), self.duplicates),
            (actions, tr("Play"), self.play), (actions, tr("Tags and visibility…"), self.edit),
            (actions, tr("Relink file…"), self.relink), (actions, tr("Relink folder…"), lambda: self.relink(True)),
            (actions, tr("Rescan"), self.rescan), (controls, tr("Back up databases…"), self.backup),
            (controls, tr("Restore a copy…"), lambda: self.backup(True)),
        ):
            if slot == self.duplicates:
                top.addStretch()
                top.addWidget(self.mode)
            button = QPushButton(text)
            button.setAutoDefault(False)
            button.clicked.connect(slot)
            row.addWidget(button)
        controls.addStretch()
        controls.addWidget(self.watch)
        self.history()

    def toggle(self, checked):
        names = set(self.w._settings.get("watched_databases", []))
        if checked:
            names.add(self.database)
        else:
            names.discard(self.database)
        self.w._settings["watched_databases"] = sorted(names)
        if checked:
            self.w._work.check_watch()
        else:
            self.w._search.cancel_watch()

    def display(self, headers, rows, title, *, failures=False):
        if not failures:
            self._failures = None
        for i in range(self.failure_controls.count()):
            self.failure_controls.itemAt(i).widget().setVisible(failures)
        self.table.clearSelection()
        self.summary.setText(title)
        self.table.clear()
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setRowCount(len(rows))
        self.rows = rows
        for i, row in enumerate(rows):
            self.table.setRowHidden(i, False)
            for j, value in enumerate(row):
                item = QTableWidgetItem(str(value or ""))
                item.setToolTip(item.text())
                self.table.setItem(i, j, item)
        self.table.resizeColumnsToContents()
        for j in range(len(headers)):
            self.table.setColumnWidth(j, min(330, self.table.columnWidth(j)))
        if not failures:
            self.filter()

    def failures(self):
        def read(worker):
            rows = []
            uri = Path(self.database).absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                for state, reason, path in db.execute(
                    "SELECT analysis_state,analysis_error,path FROM files "
                    "WHERE analysis_state IN ('unreadable','failed') AND is_missing=0 ORDER BY id"
                ):
                    worker.check()
                    rows.append((tr("Audio probe") if state == "unreadable" else tr("Analysis"), reason or "", path))
            return rows

        rows = run_job(self, tr("Failed files"), read)
        if rows is not None:
            self._failures = rows
            self.filter()

    def _update_retry(self):
        self.retry_button.setEnabled(bool(self.table.selectionModel().selectedRows()))

    def failure_page(self, offset):
        self._offset = offset
        rows = self._filtered_failures[offset:offset + 500]
        count = len(self._filtered_failures)
        self.display([tr("Status"), tr("Details"), tr("Path")], rows,
                     tr("{0:,} failures · Showing {1:,}–{2:,}", count, offset + 1 if rows else 0, offset + len(rows)),
                     failures=True)
        self.previous_page.setEnabled(offset > 0)
        self.next_page.setEnabled(offset + len(rows) < count)
        self.export_button.setEnabled(bool(count))
        self._update_retry()

    def retry_failures(self):
        if self._failures is not None and self.database == self.w.db.path and (paths := self.selected()):
            self.w._work.start_scan(paths)
            self.accept()

    def export_failures(self):
        title = tr("Export filtered failures (includes full paths)")
        path, _ = QFileDialog.getSaveFileName(self, title, "SoundExplorer-failures.json", "JSON (*.json)")
        if not path:
            return
        target = Path(path)
        if target.suffix.lower() != ".json":
            target = Path(path + ".json")
            if target.exists():
                QMessageBox.warning(self, title, tr("File already exists."))
                return
        rows = self._filtered_failures

        def export(worker):
            items = []
            for stage, reason, source in rows:
                worker.check()
                items.append(dict(stage=stage, reason=reason, path=source))
            write_object(target, {"failures": items})

        run_job(self, title, export)

    def filter(self):
        query = self.search.text().casefold()
        if self._failures is not None:
            self._filtered_failures = [row for row in self._failures if query in " ".join(row).casefold()]
            self.failure_page(0)
            return
        for i, row in enumerate(self.rows):
            self.table.setRowHidden(i, query not in " ".join(map(str, row)).casefold())

    def history(self):
        rows = self.w.studio.conn.execute("""
            SELECT datetime(created,'localtime'),action,project,count(*) OVER (PARTITION BY path,action),path
            FROM usage_log ORDER BY id DESC LIMIT 5000
        """).fetchall()
        self.display([tr("Time"), tr("Action"), tr("Project"), tr("Uses"), tr("Path")], rows,
                     tr("Latest 5,000 events · Counts include the full history for each action and file"))

    def check(self):
        result = run_job(self, tr("Check files and SQLite"), lambda worker: audit(self.database, worker))
        if result:
            title, issues = result
            self.display([tr("Status"), tr("Details"), tr("Path")], [(a, c, b) for a, b, c in issues],
                         tr("{0}  ·  {1:,} issues", title, len(issues)))

    def duplicates(self):
        scope = self.w._databases()
        mode = ("File", "PCM", "Similar")[self.mode.currentIndex()]
        result = run_job(self, tr("Compare recordings"), lambda worker: duplicate_groups(scope, mode, worker))
        if result:
            groups, errors = result
            rows = [(n, tr(mode), Path(p).name, p) for n, paths in enumerate(groups, 1) for p in paths]
            rows.extend(("", tr("Unavailable"), reason, path) for path, reason in errors)
            self.display([tr("Group"), tr("Match"), tr("File"), tr("Path")], rows,
                         tr("{0:,} groups · {1:,} read errors · Double-click a row to audition", len(groups), len(errors)))

    def selected(self):
        return list(dict.fromkeys(self.rows[i.row()][-1] for i in self.table.selectionModel().selectedRows()
                                  if not self.table.isRowHidden(i.row())))

    def play(self):
        if paths := self.selected():
            take = run_job(self, tr("Read audio"), lambda _: recording(paths[0]))
            if take:
                self.w._audition.play_take(take)

    def edit(self):
        if paths := self.selected():
            annotate(self.w, paths)

    def rescan(self):
        self.w._work.start_scan(self.w.db.get_scan_roots())
        self.accept()

    def relink(self, folder=False):
        w = self.w
        paths = self.selected()
        if folder:
            roots = w.db.get_scan_roots()
            if paths:
                roots.insert(0, str(Path(paths[0]).parent))
            old, ok = QInputDialog.getItem(self, tr("Relink folder"), tr("Original folder"), roots, 0, True)
            if not ok or not old:
                return
            new = QFileDialog.getExistingDirectory(self, tr("New location"))
        else:
            if len(paths) != 1:
                QMessageBox.information(self, tr("Relink file"), tr("Select a file first."))
                return
            old = paths[0]
            new = QFileDialog.getOpenFileName(self, tr("Replacement recording"))[0]
        if not new:
            return
        if w._work.busy(w.db.path):
            QMessageBox.information(self, tr("Relink"), tr("Wait for scanning and analysis to finish."))
            return
        if QMessageBox.question(self, tr("Update library and shared references"), tr("{0}\n\nRelink to {1}?", old, new)) != QMessageBox.Yes:
            return
        w._search.cancel_watch()
        self.watch.setEnabled(False)
        w._work.watch_timer.stop()
        w._audition.reset()
        workspace = w.coldb.path
        try:
            count = run_job(self, tr("Check and relink"), lambda worker: relocate(self.database, workspace, old, new, worker))
        finally:
            w._work.watch_timer.start()
            self.watch.setEnabled(True)
        if not count:
            return
        w._marked_paths.clear()
        w._marked_paths.update(w.coldb.get_favorites())
        w._capture_tab()
        for tab in w._tabs:
            tab.reference = remap(tab.reference, old, new)
            tab.folder_filter = remap(tab.folder_filter, old, new)
            tab.selection = replace(tab.selection, paths=tuple(remap(p, old, new) for p in tab.selection.paths),
                                    current=remap(tab.selection.current, old, new))
        w._folder_filter = w._active_tab.folder_filter
        w.clips.reload()
        if getattr(w, "picks", None):
            w.picks.refresh()
        w._update_hist_list()
        w._update_folder_tree()
        w._refresh(selection=w._active_tab.selection, reference=w._active_tab.reference)
        w._work.start_scan([new])
        self.accept()

    def backup(self, restore=False):
        source = Path(self.database).parent
        if restore:
            selected = QFileDialog.getExistingDirectory(self, tr("Select a database backup"))
            if not selected:
                return
            source = Path(selected)
        destination = QFileDialog.getExistingDirectory(self, tr("Parent folder for new database copy"))
        if not destination:
            return
        target = Path(destination) / datetime.now().strftime("SoundExplorer-%Y%m%d-%H%M%S")
        result = run_job(self, tr("Copy and verify databases"), lambda worker: snapshot(source, target, worker))
        if result and restore:
            if QMessageBox.question(self, tr("Restore on restart"), tr("Use this database folder after restart?\n{0}", result)) == QMessageBox.Yes:
                self.w._settings["db_dir"] = result
        elif result:
            QMessageBox.information(self, tr("Backup complete"), result)
