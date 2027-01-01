"""Non-destructive clips and ordered spotting bins."""
import os
import sqlite3
from pathlib import Path

from PySide6.QtCore import QMimeData, Qt, QUrl
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from soundexplorer_core.events import RegionSettings, TakeSettings, detect_takes
from soundexplorer_core.loops import clip_duration
from soundexplorer_core.source_identity import SourceIdentity
from soundexplorer_core.studio import cue_regions, recording, validate_take
from soundexplorer_services.delivery import ExportOptions, export_take

from . import theme
from .batch import run_job
from .chrome import menu_section
from .i18n import add_options, tr
from .icons import menu_icon
from .studio_controls import DragDoubleSpinBox


def takes_for_selection(w):
    paths = w.tbl.get_selected_paths()
    if len(paths) <= 1 and w.takes.enabled and (
        w._preview.pending or not w.wav.isEnabled() or not w.wav.timeline.selection or (paths and paths[0] != w._loaded_fp)
    ):
        w.statusBar().showMessage(tr("Select a take or draw a waveform range first."), 4000)
        return []
    take = w._audition.current_take()
    if take and (not paths or paths == [take["path"]]):
        return [take]
    if len(paths) == 1 and paths[0] == w._loaded_fp and w.wav.timeline.selection:
        w.statusBar().showMessage(tr("Wait for the selected range to load."), 4000)
        return []
    model = w.tbl.model()
    keys = w.tbl.get_selected_keys()
    sources = [
        (path, model.source_for_key(key))
        for path, key in zip(paths, keys, strict=False)
    ]

    def read(worker):
        batch = []
        for i, (path, database) in enumerate(sources):
            worker.check()
            worker.progress.emit(i, len(sources), os.path.basename(path))
            batch.append(recording(path, database))
        return batch

    if sources:
        return run_job(w, tr("Read selection"), read) or []
    w.statusBar().showMessage(tr("Select one or more sounds first."), 4000)
    return []


def current_bin(w):
    name = w._settings.get("clip_target", w._settings.get("spotting_bin", ""))
    return name if name and any(row[0] == name for row in w.studio.bins()) else ""


def show_picks(w, group=None):
    if not getattr(w, "picks", None):
        w.picks = PickList(w)
    if group is not None:
        w.clips.select_group(group)
    w.picks.populate(current_bin(w))
    w.picks.show()
    w.picks.raise_()


def add_picks(w, permanent=False):
    batch = takes_for_selection(w)
    if not batch:
        return
    group = current_bin(w)
    names = set()
    for (label,) in w.studio.conn.execute("SELECT json_extract(data,'$.label') FROM picks WHERE bin=?", (group,)):
        names.add(label)
    counters = {}
    for take in batch:
        base = Path(take["path"]).stem
        number = counters.get(base, 1)
        while f"{base} {number:02}" in names:
            number += 1
        counters[base] = number + 1
        take["label"] = f"{base} {number:02}"
    if permanent and len(batch) == 1 and not edit_take(w, batch[0]):
        return
    inserted = w.studio.save(batch, group)
    w.clips.added(group, inserted)
    if getattr(w, "picks", None):
        w.picks.populate(group)


def edit_take(parent, take):
    dialog = QDialog(parent)
    dialog.setWindowTitle(tr("Edit clip"))
    dialog.setMinimumWidth(460)
    layout = QFormLayout(dialog)
    strings = {}
    for key, label in (("label", tr("Name")), ("group", tr("Group")), ("tags", tr("Tags")), ("note", tr("Notes"))):
        strings[key] = QLineEdit(take.get(key, Path(take["path"]).stem if key == "label" else ""))
        layout.addRow(label, strings[key])
    values = {}
    for key, label, low, high in (
        ("start", tr("Start frame"), 0, take["frames"] - 1), ("end", tr("End frame"), 1, take["frames"]),
        ("anchor", tr("Sync frame"), 0, take["frames"] - 1), ("gain", tr("Gain · dB"), -120, 48),
        ("speed", tr("Playback speed"), 0.01, 4), ("rating", tr("Rating"), 0, 5),
    ):
        spin = DragDoubleSpinBox()
        spin.setDecimals(4 if key == "speed" else 1 if key == "gain" else 0)
        spin.setRange(low, high)
        spin.setValue(take.get(key, 0))
        if take.get("loop") and key in ("start", "end"):
            spin.setEnabled(False)
            spin.setToolTip(tr("Edit loop boundaries in Loop Maker."))
        values[key] = spin
        layout.addRow(label, spin)
    sync = QPushButton(tr("Sync to start"))
    sync.clicked.connect(lambda: values["anchor"].setValue(values["start"].value()))
    layout.addRow(sync)
    flags = {}
    for key, label in (("favorite", tr("Favorite")), ("reverse", tr("Reverse"))):
        flags[key] = QCheckBox(label)
        flags[key].setChecked(take.get(key, False))
        layout.addRow(flags[key])
    state = QComboBox()
    add_options(state, ["Candidate", "Used", "Transferred", "Rejected"])
    state.setCurrentIndex(state.findData(take.get("status", "Candidate")))
    layout.addRow(tr("Status"), state)
    warning = QLabel()
    layout.addRow(warning)
    buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
    layout.addRow(buttons)

    def save():
        candidate = dict(take, status=state.currentData())
        candidate.update({key: field.text().strip() for key, field in strings.items()})
        candidate.update({key: field.value() if field.decimals() else int(field.value()) for key, field in values.items()})
        candidate.update({key: field.isChecked() for key, field in flags.items()})
        try:
            validate_take(candidate)
        except ValueError as exc:
            warning.setText(str(exc))
            return
        take.update(candidate)
        dialog.accept()

    buttons.accepted.connect(save)
    buttons.rejected.connect(dialog.reject)
    result = dialog.exec()
    dialog.deleteLater()
    return result


def import_events(w, cues=False):
    batch = takes_for_selection(w)
    if not batch:
        return
    config = w._settings
    edited = None
    if len(batch) == 1 and w.takes.automatic and w.takes.edits and batch[0]["path"] == w._loaded_fp:
        edited = w.takes.bounds.copy()
    settings = RegionSettings.from_config(config)
    trim = TakeSettings.from_config(config)
    detected = None
    source = w._audition._loaded_source
    if (not cues and len(batch) == 1 and batch[0]["path"] == w._loaded_fp
            and settings.mode == "auto" and not w.takes.edits and source is not None):
        preview = w.takes.all if w.takes.enabled else w.takes.original
        if preview is not None:
            detected = preview.copy()
    if not cues and len(batch) == 1 and w.takes.automatic and batch[0]["path"] == w._loaded_fp:
        # An automatic audition is not a manual restriction on a batch operation.
        batch[0].update(start=0, end=batch[0]["frames"])

    def segment(worker):
        picks = []
        for index, take in enumerate(batch):
            worker.check()
            name = Path(take["path"]).stem
            worker.progress.emit(index, len(batch), name)
            if cues:
                picks.extend(cue_regions(take))
                continue
            if edited is None:
                current = detected is not None and source == SourceIdentity.from_stat(os.stat(take["path"]))
                rate, events = detect_takes(take["path"], settings, worker.check, take["start"], take["end"],
                                            detected=detected if current else None)
                bounds = [trim.bounds(event, rate, take["start"], take["end"]) for event in events]
            else:
                bounds = edited
            for n, (start, end, anchor) in enumerate(bounds, 1):
                worker.check()
                picks.append(dict(take, start=start, end=end, anchor=anchor, label=f"{name} {n:03}"))
        return picks

    results = run_job(w, tr("Read WAV cues") if cues else tr("Detect events"), segment)
    if results:
        group = current_bin(w)
        w.clips.added(group, w.studio.save(results, group))
        show_picks(w, group)
    elif results == []:
        w.statusBar().showMessage(tr("No matching events found."), 5000)


class ClipTable(QTableWidget):
    def __init__(self, dialog):
        super().__init__(0, 9, dialog)
        self.dialog = dialog
        self.setDragEnabled(True)
        self.setDragDropMode(QTableWidget.DragOnly)

    def startDrag(self, actions):
        self.dialog.transfer(drag=True)


class PickList(QDialog):
    def __init__(self, w):
        super().__init__(w)
        self.w = w
        self.setWindowTitle(tr("Manage clips"))
        self.setWindowFlag(Qt.Tool, True)
        self.resize(980, 540)
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.bins = QComboBox()
        self.bins.setMinimumWidth(180)
        self.bins.currentIndexChanged.connect(self.choose)
        top.addWidget(self.bins)
        self.query = QLineEdit()
        self.query.setPlaceholderText(tr("Name, tags, notes or path"))
        self.query.setClearButtonEnabled(True)
        self.query.textChanged.connect(self.refresh)
        top.addWidget(self.query, 1)
        self.starred = QCheckBox(tr("Favorites"))
        self.starred.toggled.connect(self.refresh)
        top.addWidget(self.starred)
        self.duration = []
        for label in (tr("Min"), tr("Max")):
            spin = DragDoubleSpinBox()
            spin.setDecimals(3)
            spin.setRange(0, 86400)
            spin.setSuffix(" s")
            spin.setSpecialValueText(label)
            spin.setAccessibleName(label + " duration")
            spin.valueChanged.connect(self.refresh)
            self.duration.append(spin)
            top.addWidget(spin)
        layout.addLayout(top)
        commands = QHBoxLayout()
        layout.addLayout(commands)
        self.table = ClipTable(self)
        self.table.setHorizontalHeaderLabels([tr("Name"), tr("Duration"), tr("Rating"), tr("Group"), tr("Tags"), tr("Status"), tr("Speed"), tr("Source"), tr("Notes")])
        self.table.setColumnWidth(0, 210)
        self.table.setColumnWidth(2, 65)
        self.table.setColumnWidth(7, 180)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.doubleClicked.connect(self.play)
        layout.addWidget(self.table)
        bottom = QHBoxLayout()
        layout.addLayout(bottom)
        self.rows = []
        for row, label, handler in (
            (commands, tr("New bin…"), self.create),
            (commands, tr("Add selection"), lambda: add_picks(w)),
            (commands, tr("Detect events"), lambda: import_events(w)),
            (commands, tr("Import cues"), lambda: import_events(w, True)),
            (commands, tr("Save collection…"), self.save_collection),
            (bottom, tr("Play"), self.play), (bottom, tr("Edit…"), self.edit),
            (bottom, tr("Move up"), lambda: self.move(-1)), (bottom, tr("Move down"), lambda: self.move(1)),
            (bottom, tr("More"), self.more),
            (bottom, tr("Copy WAV files"), self.transfer),
            (bottom, tr("Export…"), self.export), (bottom, tr("Send to REAPER…"), self.reaper),
        ):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.clicked.connect(handler)
            row.addWidget(button)
        self.summary = QLabel()
        commands.addStretch()
        commands.addWidget(self.summary)

    def populate(self, name):
        self.bins.blockSignals(True)
        self.bins.clear()
        self.bins.addItem(tr("Unsorted"), "")
        for group, permanent in self.w.studio.bins():
            self.bins.addItem((tr("Collection · ") if permanent else tr("Bin · ")) + group, group)
        self.bins.setCurrentIndex(max(0, self.bins.findData(name)))
        self.bins.blockSignals(False)
        self.refresh()

    def choose(self):
        self.w.clips.select_group(self.bins.currentData())
        self.refresh()

    def refresh(self):
        group = self.bins.currentData()
        self.w.clips.reload()
        self.rows = list(self.w.studio.picks(group, self.query.text(), self.duration[0].value(),
                                            self.duration[1].value(), self.starred.isChecked()))
        self.table.setRowCount(len(self.rows))
        for i, take in enumerate(self.rows):
            length = clip_duration(take)
            cells = [take["label"], f"{length:.3f} s", take.get("rating") or "", take.get("group", ""),
                     take.get("tags", ""), tr(take.get("status", "Candidate")),
                     f"{take['speed'] * 100:g}%", os.path.basename(take["path"]), take.get("note", "")]
            for j, text in enumerate(cells):
                item = QTableWidgetItem(str(text))
                if j == 1:
                    item.setFont(theme.tabular_font())
                item.setToolTip(tr("{0} – {1} · Sync {2}", take['start'], take['end'], take['anchor']))
                self.table.setItem(i, j, item)
        self.summary.setText(tr("{0:,} clips", len(self.rows)))

    def selected(self):
        return [self.rows[i.row()] for i in sorted(self.table.selectionModel().selectedRows(), key=lambda i: i.row())]

    def play(self):
        if items := self.selected():
            self.w._audition.play_take(items[0])

    def create(self, permanent=False):
        name, ok = QInputDialog.getText(self, tr("New clip collection") if permanent else tr("New spotting bin"), tr("Name"))
        if not ok or not name.strip():
            return
        try:
            created = self.w.studio.create(name, permanent)
        except sqlite3.IntegrityError:
            QMessageBox.warning(self, tr("Name already used"), tr("Choose a different name."))
            return None
        if not permanent:
            self.w.clips.select_group(created)
            self.populate(created)
        return created

    def save_collection(self):
        batch = self.selected() or self.rows
        if batch and (name := self.create(True)):
            self.w.studio.save(batch, name)
            cid, _ = self.w.coldb.create_collection(name)
            self.w.coldb.add_to_collection(cid, [t["path"] for t in batch])
            self.w._update_col_list()
            self.w.clips.select_group(name)
            self.populate(name)

    def edit(self):
        items = self.selected()
        if items and edit_take(self, items[0]):
            self.w.studio.save(items[:1], items[0]["bin"], replace_ids=[items[0]["id"]])
            self.refresh()

    def move(self, direction):
        items = self.selected()
        if len(items) == 1:
            self.w.studio.move(items[0]["id"], direction)
            self.refresh()
            self.table.selectRow(self.rows.index(next(t for t in self.rows if t["id"] == items[0]["id"])))

    def more(self):
        from .layers import layer_actions

        items = self.selected()
        menu = QMenu(self)
        layer_actions(menu, self.w, items, self)
        if not items:
            menu.exec(self.cursor().pos())
            menu.deleteLater()
            return
        menu_section(menu, tr("Clips"))
        copy = menu.addMenu(menu_icon("copy"), tr("Copy to"))
        copy.setObjectName("contextMenu")
        for name in [""] + [n for n, _ in self.w.studio.bins()]:
            copy.addAction(
                menu_icon("folder"), name or tr("Unsorted"),
                lambda checked=False, group=name: self.w.studio.save(items, group),
            )
        maker = menu.addAction(menu_icon("loop"), tr("Loop Maker…"))
        maker.setEnabled(len(items) == 1)
        save = menu.addAction(menu_icon("refresh"), tr("Update from waveform"))
        save.setEnabled(len(items) == 1 and not items[0].get("loop") and self.w._loaded_fp == items[0]["path"])
        split = menu.addAction(menu_icon("split"), tr("Split at playhead"))
        frame = self.w.player.current_frame
        split.setEnabled(save.isEnabled() and items[0]["start"] < frame < items[0]["end"])
        merge = menu.addAction(menu_icon("merge"), tr("Merge selected regions"))
        merge.setEnabled(len(items) > 1 and len({i["path"] for i in items}) == 1 and not any(i.get("loop") for i in items))
        discard = menu.addAction(menu_icon("trash"), tr("Remove selected entries…"))
        action = menu.exec(self.cursor().pos())
        menu.deleteLater()
        if action == maker:
            from .loop_maker import open_loop_maker
            open_loop_maker(self.w, items[0])
            self.refresh()
            return
        if action == save:
            current = self.w._audition.current_take()
            if not current:
                return
            updated = [dict(items[0], **current)]
        elif action == split:
            item = items[0]
            updated = [dict(item, end=frame, anchor=min(item["anchor"], frame - 1)),
                       dict(item, start=frame, anchor=max(item["anchor"], frame), label=item["label"] + " B")]
        elif action == merge:
            updated = [dict(items[0], start=min(i["start"] for i in items), end=max(i["end"] for i in items))]
        elif action == discard:
            self.w.clips.delete_clips(items, self)
            return
        else:
            self.refresh()
            return
        self.w.studio.save(updated, items[0]["bin"], replace_ids=[item["id"] for item in items])
        self.refresh()

    def transfer(self, drag=False):
        self.transferred(transfer_clips(self.w, self.table, self.selected(), drag))

    def export(self):
        from .delivery import export_dialog

        items = self.selected() or self.rows
        if items:
            self.transferred(export_dialog(self.w, items))

    def reaper(self):
        from .delivery import reaper_dialog

        items = self.selected() or self.rows
        if items:
            self.transferred(reaper_dialog(self.w, items))

    def transferred(self, batch):
        if batch:
            mark_transferred(self.w, batch)
            self.refresh()


def mark_transferred(w, batch):
    with w.studio.conn:
        w.studio.conn.executemany("UPDATE picks SET data=json_set(data,'$.status','Transferred') WHERE id=?",
                                  ((t["id"],) for t in batch))


def transfer_clips(w, table, batch, drag, *, options=None):
    if not batch:
        return
    directory = w.wav._transfer_dir
    options = options or ExportOptions(speed=True, reverse=True)

    def render(worker):
        files = []
        for i, take in enumerate(batch, 1):
            worker.check()
            worker.progress.emit(i - 1, len(batch), take["label"])
            files.append(str(export_take(take, directory, i, options, worker.isInterruptionRequested)))
        return files

    files = run_job(table, tr("Prepare clips"), render)
    if not files:
        return
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(path) for path in files])
    mime.setText("\r\n".join(files))
    if drag:
        operation = QDrag(table)
        operation.setMimeData(mime)
        if operation.exec(Qt.CopyAction) != Qt.CopyAction:
            return
    else:
        QApplication.clipboard().setMimeData(mime)
    for take, path in zip(batch, files, strict=True):
        w.studio.record(tr("Drag") if drag else tr("Copy"), take["path"], detail=dict(take=take, output=path))
    return batch
