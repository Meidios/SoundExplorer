"""Non-destructive loop editing from a waveform selection or a saved clip."""
import os
import random
import sqlite3
from dataclasses import replace
from pathlib import Path

import soundfile as sf
from PySide6.QtCore import QByteArray, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from soundexplorer_core.loop_analysis import candidates
from soundexplorer_core.loops import CURVES, Loop, check_source
from soundexplorer_core.source_identity import SourceIdentity
from soundexplorer_core.studio import validate_take
from soundexplorer_services.delivery import ExportOptions

from . import theme
from .batch import BatchWorker, run_job
from .chrome import button, describe
from .controls import ElidedLabel
from .delivery import combo, reaper_dialog
from .i18n import tr
from .icons import icon
from .loop_controls import (
    ClipNameDialog,
    DragButton,
    FadeValue,
    FindLoopsButton,
    LoopEditBar,
    LoopTable,
    LoopValue,
    loop_labels,
)
from .loop_preview import LoopAudition, SeamView, inspect_join
from .loop_waveform import CutPoint, LoopWaveform, loop_timecode
from .spotting import current_bin, transfer_clips
from .studio_controls import DragSpinBox
from .studio_controls import action as _action


def open_loop_maker(w, take=None):
    selection = take is None
    if selection:
        take = w._audition.current_take()
    if not take or w._preview.pending:
        w.statusBar().showMessage(tr("Wait for the waveform to load before editing a loop."), 4000)
        return
    try:
        stat = os.stat(take["path"])
        version = SourceIdentity.from_stat(stat)
        if selection and w._audition._loaded_source and version != w._audition._loaded_source:
            raise ValueError(tr("Recording changed. Reload the waveform first."))
        if take.get("loop"):
            check_source(SourceIdentity(*take["loop"]["source"]), stat)
        dialog = LoopMaker(w, take, version)
    except (OSError, ValueError) as exc:
        w.statusBar().showMessage(str(exc), 6000)
        return
    try:
        dialog.exec()
    finally:
        dialog.shutdown()
        dialog.deleteLater()


class LoopMaker(QDialog):
    def __init__(self, w, take, version):
        super().__init__(w)
        self.w, self.take, self.source = w, take, version
        self.rate = take["rate"]
        self.play_rate = self.rate * take["speed"]
        self.lo, self.hi = (take.get("loop") or {}).get("bounds", (take["start"], take["end"]))
        self.scope = dict(take, start=self.lo, end=self.hi)
        self.scope.pop("loop", None)
        if take.get("loop"):
            initial = Loop.from_clip(take)
        else:
            fade = min((self.hi - self.lo) // 6, round(self.rate * 150 / 1000))
            initial = Loop(self.lo, self.hi, fade if fade >= 2 else 0, "S-curve")
        self.loops = [initial]
        self.kept = {0}
        self.index = 0
        self.history = []
        self.redo_history = []
        self.manual = None
        self.play_order = []
        self.active_slot = 0
        self.scores = {}
        self.worker = None
        self.verified = False
        self.revision = 0
        self.closed = False
        self.inspect_timer = QTimer(self, singleShot=True)
        self.inspect_timer.timeout.connect(self.inspect)
        self.setWindowTitle(tr("Loop Maker · {0}", Path(take['path']).name))
        self.resize(1160, 720)
        geometry = w._settings.get("loop_maker_geometry")
        if isinstance(geometry, str) and len(geometry) <= 1024:
            self.restoreGeometry(QByteArray.fromBase64(geometry.encode("utf-8")))
        layout = QVBoxLayout(self)
        layout.setSpacing(theme.GAP)
        layout.setContentsMargins(*([theme.INSET] * 4))

        def row(*items):
            line = QHBoxLayout()
            line.setSpacing(theme.GAP)
            for widget in items:
                if widget is None:
                    line.addStretch()
                else:
                    line.addWidget(QLabel(widget) if isinstance(widget, str) else widget,
                                   int(isinstance(widget, ElidedLabel)))
            return line

        self.target = LoopValue(0, (self.hi - self.lo) / self.play_rate, " s")
        self.target.setValue(initial.frames / self.play_rate)
        describe(self.target, tr("Target output duration including overlap and playback speed"))
        self.exact = QCheckBox(tr("Exact"))
        self.exact.setChecked(True)
        self.exact.setToolTip(tr("Keep target length to the nearest frame. Otherwise allow up to 25 ms of phase adjustment."))
        self.amount = DragSpinBox()
        self.amount.setRange(1, 32)
        self.amount.setFixedWidth(self.amount.fontMetrics().horizontalAdvance("32") + 46)
        self.amount.setValue(6)
        describe(self.amount, tr("Maximum candidates"))
        self.auto_length = QCheckBox(tr("Auto length"))
        self.auto_length.setToolTip(tr("Find loops at several lengths. Align duration still uses the target."))
        self.auto_length.toggled.connect(self.length_mode)
        self.search = FindLoopsButton(tr("Find loops"))
        self.search.setAutoDefault(False)
        self.search.clicked.connect(self.find)
        self.search.setObjectName("primary")
        self.match = _action(tr("Align duration"), self.match_length)
        describe(self.match, tr("Match kept loops to target"))
        self.count = QLabel()
        self.count.setObjectName("secondary")
        self.table = LoopTable()
        self.table.setAccessibleName(tr("Loop candidates"))
        self.table.setToolTip(tr("Drag a row to a DAW track to export just that loop"))
        self.table.dragRequested.connect(self.drag)
        self.table.setHorizontalHeaderLabels([tr("Keep"), tr("In"), tr("Out"), tr("Output"), tr("Score")])
        self.table.horizontalHeaderItem(0).setToolTip(tr("Keep for Clips, alignment and playback · DAW buttons use every row"))
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(theme.ROW)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)
        for col in (0, 3, 4):
            header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.table.setMinimumWidth(max(310, self.table.fontMetrics().horizontalAdvance("00:00.0") * 4 + 110))
        self.table.setMinimumHeight(86)
        self.restore_button = _action(tr("Restore manual"), self.restore_manual)
        self.restore_button.setToolTip(tr("Return to the loop before searching · Undo to return to the list"))
        self.use_button = _action(tr("Use selected"), self.use_selected)
        self.use_button.setObjectName("addClip")
        self.use_button.setToolTip(tr("Make the highlighted loop the only output · Undo to restore all candidates"))
        self.wave = LoopWaveform(self)
        self.wave.changing.connect(self.dragging)
        self.wave.changed.connect(self.trim)
        self.start = CutPoint(self.lo, self.hi - 1, self.rate)
        self.end = CutPoint(self.lo + 1, self.hi, self.rate)
        describe(self.start, tr("Start · inclusive source frame"))
        describe(self.end, tr("End · exclusive source frame"))
        self.fade = FadeValue(500 * (self.hi - self.lo) / self.rate)
        for field, padding in ((self.fade, 40), (self.target, 54)):
            widest = field.textFromValue(field.maximum()) + field.suffix()
            field.setFixedWidth(field.fontMetrics().horizontalAdvance(widest) + padding)
        describe(self.fade, tr("Crossfade for all candidates · Wheel 10 ms · Shift + wheel 1 ms"))
        self.curve = combo(CURVES)
        self.curve.setIconSize(QSize(22, 22))
        for i, symbol in enumerate(("fade_linear", "fade_power", "fade_s")):
            self.curve.setItemIcon(i, icon(symbol))
        describe(self.curve, tr("Crossfade curve"))
        self.undo = button("undo", tr("Undo loop edit · Ctrl+Z"), 28)
        self.redo = button("redo", tr("Redo loop edit · Ctrl+Y"), 28)
        self.undo.clicked.connect(self.undo_change)
        self.redo.clicked.connect(self.redo_change)
        self.summary = QLabel()
        self.summary.setObjectName("loopDuration")
        # Keep the translated output label compact enough for the single-line edit bar.
        self.summary.setFont(theme.numeric_font(self, industrial=False))
        cuts = row(tr("In"), self.start, tr("Out"), self.end, self.summary, None)
        self.zoom = combo([0.25, 1, 5, 10, 25, 50, 100, 250, 500])
        for i in range(self.zoom.count()):
            value = self.zoom.itemData(i)
            self.zoom.setItemText(i, f"± {value:g} ms" if value >= 1 else f"± {value * 1000:g} µs")
        self.zoom.setCurrentIndex(4)
        describe(self.zoom, tr("Zoom around the join"))
        self.view = SeamView(self.zoom, take["channels"])
        seam = row(tr("Cross Fade"), self.fade, self.curve, None, tr("Loop seam"), self.zoom)
        self.edit_bar = LoopEditBar(cuts, seam)
        self.details = ElidedLabel()
        self.details.setMinimumHeight(22)
        self.play_button = _action(tr("Play loop"), self.play)
        self.play_button.setObjectName("loopPlay")
        self.play_button.setIcon(icon("play"))
        describe(self.play_button, tr("Start at the cursor · Space to play or stop"))
        self.stop_button = button("stop", tr("Stop preview"))
        self.play_mode = combo(["Sequential", "Random"])
        describe(self.play_mode, tr("Start with the selected row. An unchecked loop plays alone."))
        self.now = ElidedLabel()
        self.now.setFont(theme.numeric_font(self))
        self.fit_loop = button("zoom_range", tr("Zoom to loop"), 28)
        self.fit_all = button("fit_range", tr("Show entire source"), 28)
        self.fit_loop.clicked.connect(self.wave.fit_selection)
        self.fit_all.clicked.connect(self.wave.fit_all)
        play_row = row(self.play_button, self.stop_button, self.play_mode, self.now,
                       self.undo, self.redo, self.fit_loop, self.fit_all)
        self.default_name = take.get("label") or Path(take["path"]).stem
        if not take.get("loop"):
            self.default_name += tr(" Loop")
        self.save_button = _action(tr("Add Clips"), self.save)
        self.save_button.setObjectName("addClip")
        self.save_button.setProperty("loopOutput", True)
        self.update_button = _action(tr("Update Clip…"), self.update_clip)
        self.update_button.setVisible("id" in take)
        self.send_button = _action(tr("Send to DAW…"), self.send)
        self.send_button.setIcon(icon("send"))
        self.send_button.setToolTip(tr("Send all listed loops to REAPER as rendered audio"))
        self.drag_button = DragButton()
        self.drag_button.requested.connect(self.drag)
        self.drag_button.clicked.connect(lambda: self.message.setText(self.drag_button.toolTip()))
        self.message = ElidedLabel()
        self.message.setMinimumHeight(24)
        self.wave.detailError.connect(self.message.setText)
        self.sidebar = QFrame()
        self.sidebar.setObjectName("sidebarSection")
        side = QVBoxLayout(self.sidebar)
        side.setContentsMargins(*([theme.INSET] * 4))
        side.setSpacing(theme.GAP)
        heading = QLabel(tr("Loop candidates"))
        heading.setObjectName("supportHeading")
        side.addLayout(row(heading, None, self.count))
        side.addLayout(row(tr("Target"), self.target, None, self.match))
        side.addLayout(row(self.exact, self.auto_length, None, tr("Max"), self.amount))
        side.addWidget(self.search)
        side.addWidget(self.table, 1)
        side.addLayout(row(self.restore_button, None, self.use_button))

        editor = QVBoxLayout()
        editor.setSpacing(theme.GAP)
        editor.addLayout(play_row)
        editor.addWidget(self.wave, 3)
        editor.addWidget(self.edit_bar)
        editor.addWidget(self.view, 2)
        self.details.setObjectName("secondary")
        editor.addWidget(self.details)
        body = QHBoxLayout()
        body.setSpacing(theme.INSET)
        body.addWidget(self.sidebar, 1)
        body.addLayout(editor, 2)
        layout.addLayout(body, 1)
        layout.addLayout(row(self.send_button, self.drag_button, self.message,
                             self.save_button, self.update_button, _action(tr("Close"), self.reject)))
        self.audition = LoopAudition(w, self)
        self.wave.cursorMoved.connect(self.audition.seek)
        self.stop_button.clicked.connect(self.stop)
        self.table.currentCellChanged.connect(self.select)
        self.table.itemChanged.connect(self.check)
        for control in (self.start, self.end, self.fade):
            control.valueChanged.connect(self.edit)
        self.curve.currentIndexChanged.connect(self.edit)
        self.zoom.currentIndexChanged.connect(self.schedule)
        self.play_mode.currentIndexChanged.connect(self.refresh_preview)
        QShortcut(QKeySequence.Undo, self, self.undo_change)
        QShortcut(QKeySequence.Redo, self, self.redo_change)
        self.space = QShortcut(QKeySequence(Qt.Key_Space), self, self.toggle)
        self.space.setAutoRepeat(False)
        self.refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        longest = tr("Output {0:.1f} s", (self.hi - self.lo) / self.play_rate)
        self.summary.setMinimumWidth(self.summary.fontMetrics().horizontalAdvance(longest) + 2)
        # Include the new output label width when measuring the first row.
        self.edit_bar.layout().activate()
        # Use spare sidebar width before wrapping the edit controls on small screens.
        available = event.size().width() - 3 * theme.INSET - self.edit_bar.single_row_width()
        self.sidebar.setMaximumWidth(max(self.sidebar.minimumSizeHint().width(), available))

    def length_mode(self):
        self.exact.setEnabled(not self.auto_length.isChecked())

    def dragging(self, bounds):
        if bounds == (self.current.start, self.current.end):
            self.sync_edits()
            return
        start, end = bounds
        with QSignalBlocker(self.start), QSignalBlocker(self.end):
            self.start.setValue(start)
            self.end.setValue(end)
        self.show_length(replace(self.current, start=start, end=end))

    def trim(self, bounds):
        if bounds != (self.current.start, self.current.end):
            self.edit()

    def restore_manual(self):
        if self.manual:
            self.commit([self.manual], reset=True)

    def use_selected(self):
        self.commit([self.current], reset=True)

    @property
    def current(self):
        return self.loops[self.index]

    def snapshot(self):
        return self.loops, self.kept.copy(), self.index, self.manual, self.target.value()

    def commit(self, loops, *, reset=False, manual=None):
        for loop in loops:
            loop.validate(self.lo, self.hi)
        self.history = self.history[-49:] + [self.snapshot()]
        self.redo_history.clear()
        follow = abs(self.target.value() - self.current.frames / self.play_rate) <= .000001
        if reset:
            self.stop()
            self.manual = manual
            self.kept, self.index = set(range(len(loops))), 0
            self.wave.cue = None
        self.loops = loops
        if (follow and not reset) or (reset and manual is None):
            self.target.setValue(self.current.frames / self.play_rate)
        self.refresh()

    def undo_change(self):
        self.restore_edit(self.history, self.redo_history)

    def redo_change(self):
        self.restore_edit(self.redo_history, self.history)

    def restore_edit(self, source, destination):
        if not source:
            return
        self.stop()
        destination.append(self.snapshot())
        row, count = self.index, len(self.loops)
        self.loops, self.kept, self.index, self.manual, target = source.pop()
        if self.index != row or len(self.loops) != count:
            self.wave.cue = None
        self.target.setValue(target)
        self.refresh()

    def refresh(self):
        for control in (self.restore_button, self.use_button):
            control.setVisible(self.manual is not None)
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(self.loops))
            for i, loop in enumerate(self.loops):
                seconds = round(loop.frames / self.take["speed"]) / self.rate
                cuts = [loop_timecode(f, self.rate) for f in (loop.start, loop.end)]
                values = [f"{i + 1:02}", *cuts, f"{seconds:.1f} s", ""]
                for col, text in enumerate(values):
                    cell = QTableWidgetItem(text)
                    if not col:
                        cell.setCheckState(Qt.Checked if i in self.kept else Qt.Unchecked)
                    else:
                        cell.setTextAlignment(Qt.AlignCenter)
                    cell.setFont(theme.numeric_font(self))
                    self.table.setItem(i, col, cell)
            self.table.setCurrentCell(self.index, 1)
        self.undo.setEnabled(bool(self.history))
        self.redo.setEnabled(bool(self.redo_history))
        self.sync_edits()
        self.refresh_kept()

    def sync_edits(self):
        loop = self.current
        self.wave.show_loop(loop, reveal=True)
        for field, value in ((self.start, loop.start), (self.end, loop.end), (self.fade, loop.fade * 1000 / self.rate)):
            with QSignalBlocker(field):
                field.setValue(value)
        with QSignalBlocker(self.curve):
            self.curve.setCurrentIndex(self.curve.findData(loop.curve))
        self.show_length(loop)

    def show_length(self, loop):
        seconds = round(loop.frames / self.take["speed"]) / self.rate
        self.summary.setText(tr("Output {0:.1f} s", seconds))

    def select(self, row, *_):
        if row < 0 or row == self.index:
            return
        self.index = row
        self.wave.cue = None
        self.sync_edits()
        self.refresh_preview()

    def check(self, cell):
        if cell.column() == 0:
            change = self.kept.add if cell.checkState() == Qt.Checked else self.kept.discard
            change(cell.row())
            self.refresh_kept()

    def refresh_kept(self):
        count = len(self.kept)
        self.save_button.setText(tr("Add Clip…") if count == 1 else tr("Add {0} Clips…", count))
        self.save_button.setEnabled(bool(count))
        self.update_button.setEnabled(count == 1)
        suffix = f" ({len(self.loops)})" if len(self.loops) > 1 else ""
        self.send_button.setText(tr("Send to DAW{0}…", suffix))
        self.drag_button.setText(tr("Drag to DAW{0}", suffix))
        self.match.setEnabled(bool(count))
        self.play_mode.setEnabled(count > 1)
        self.count.setText(tr("{0} of {1} kept", count, len(self.loops)))
        self.show_hint()
        self.refresh_preview()

    def show_hint(self):
        self.message.setText(tr("Select a loop · Space to play or stop") if self.manual
                             else tr("Click to place playhead · Space to play or stop"))

    def edit(self):
        fade = round(self.fade.value() * self.rate / 1000)
        loops = [replace(loop, fade=fade, curve=self.curve.currentData()) for loop in self.loops]
        loops[self.index] = replace(loops[self.index], start=int(self.start.value()), end=int(self.end.value()))
        try:
            if loops != self.loops:
                self.commit(loops)
        except ValueError as exc:
            self.sync_edits()
            self.message.setText(str(exc))

    def find(self):
        self.stop()
        auto = self.auto_length.isChecked()
        loop = self.current
        target = loop.frames if auto else round(self.target.value() * self.play_rate)
        count, exact = self.amount.value(), not auto and self.exact.isChecked()
        multiple = count > 1
        if multiple and not loop.fade:
            self.message.setText(tr("Set a crossfade to find interchangeable loops."))
            return
        minimum = max(4, loop.fade * (2 if multiple else 1))
        if target + loop.fade > self.hi - self.lo or target < (4 if auto else minimum):
            self.message.setText(tr("Choose a target that fits the source range with the current fade."))
            return

        def search(worker):
            return candidates(self.scope, self.source, target, loop.fade, loop.curve, count, exact, worker.check,
                              auto=auto, interchangeable=multiple)

        found = run_job(self, tr("Find loops"), search)
        if not found:
            if found is not None:
                self.message.setText(tr("No audible candidates. Adjust the target or edit the source frames manually."))
            return
        bridge = found[0].loop.start if len(found) > 1 else None
        loops = [replace(c.loop, bridge=bridge) for c in found]
        self.scores = {item: c.seam for item, c in zip(loops, found, strict=True)}
        self.commit(loops, reset=True, manual=self.manual or loop)
        if len(loops) == 1 and not auto:
            self.message.setText(tr("One fit · Try Auto length or a shorter target"))

    def match_length(self):
        frames = round(self.target.value() * self.play_rate)
        try:
            loops = [loop.aligned(frames, self.lo, self.hi) if i in self.kept else loop
                     for i, loop in enumerate(self.loops)]
            if loops != self.loops:
                self.commit(loops)
            self.target.setValue(frames / self.play_rate)
            self.exact.setChecked(True)
        except ValueError as exc:
            self.message.setText(str(exc))

    def next_row(self):
        if not self.play_order:
            return self.index
        if self.active_slot + 1 < len(self.play_order):
            return self.play_order[self.active_slot + 1]
        return self.audition.following_row()

    def refresh_preview(self):
        if self.audition.player and self.audition.player.playing:
            self.play()
        else:
            self.schedule()

    def schedule(self, *, following=False):
        self.revision += 1
        if self.worker:
            self.worker.requestInterruption()
        # Playback can advance faster than the debounce for manual edits. Keep the
        # last waveform visible until the new pair is ready, even for short loops.
        self.inspect_timer.start(0 if following else 65)
        if not following:
            self.view.error = ""
            self.view.data = None
            self.view.update()
        self.show_scores()

    def inspect(self):
        if self.worker or self.closed:
            return
        a, b = self.current, self.loops[self.next_row()]
        radius = max(1, round(self.zoom.currentData() * self.rate / 1000))
        missing = [loop for loop in self.loops if loop not in self.scores]
        self.worker = BatchWorker(lambda worker: inspect_join(self.scope, self.source, a, b, radius,
                                                             missing, worker), self)
        self.worker.revision = self.revision
        self.worker.finished.connect(self.inspected)
        self.worker.start()

    def inspected(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        if self.closed:
            return
        if worker.revision != self.revision:
            if not self.inspect_timer.isActive():
                self.inspect_timer.start(0)
            return
        if worker.error:
            self.verified = False
            self.stop()
            self.view.data = None
            self.view.error = tr("Could not inspect the join.")
            self.view.update()
            self.message.setText(worker.error)
            return
        self.verified = True
        scores, result = worker.result
        self.scores.update(scores)
        self.show_scores()
        reverse = self.take["reverse"]
        head = self.current if reverse else self.loops[self.next_row()]
        left = self.current.fade
        right = head.fade if head.bridge is not None and head.bridge != head.start else 0
        if reverse:
            left, right = right, left
        self.view.data = result, left, right, self.current.curve
        self.view.update()

    def show_scores(self):
        with QSignalBlocker(self.table):
            for i, loop in enumerate(self.loops):
                seam = self.scores.get(loop)
                if seam:
                    cell = self.table.item(i, 4)
                    cell.setText(f"{seam.score:.1f}")
                    material = tr("Periodic") if seam.periodic else tr("Ambient")
                    cell.setToolTip(material + " · " + tr("Source cut quality before crossfade · Higher is better"))
        seam = self.scores.get(self.current)
        if not seam:
            self.details.setText("")
            return
        text = (tr("Step {0:.1%}  Slope {1:.1f}  Corr {2:.1f}  Level {3:.1f} dB  Spectrum {4:.1f}  Crest {5:.1f}", seam.jump, seam.slope, seam.correlation, seam.energy_db, seam.spectrum, seam.transient))
        if not seam.crossing:
            text += tr("  ·  No shared zero crossing")
        self.details.setText(text)
        self.details.setToolTip(text + tr("\nSource cut · all channels · Step as % of full scale, slope and crest relative to RMS. "
                                "Correlation uses the overlap when available."))

    def toggle(self):
        if self.audition.player and self.audition.player.playing:
            self.stop()
        else:
            self.play()

    def audition_row(self, slot):
        # Audition changes the active row without changing the Clip checklist.
        changed = self.active_slot != slot
        self.active_slot = slot
        row = self.play_order[slot]
        if self.index != row:
            changed = True
            self.index = row
            self.wave.cue = None
            with QSignalBlocker(self.table):
                self.table.setCurrentCell(row, 1)
            self.sync_edits()
        target = self.next_row()
        self.now.setText(tr("Loop {0:02}", row + 1) if row == target else tr("{0:02} to {1:02}", row + 1, target + 1))
        if changed:
            self.schedule(following=True)

    def play(self):
        # A highlighted, unchecked result can still be auditioned on its own.
        rows = sorted(self.kept) if self.index in self.kept else [self.index]
        start = rows.index(self.index)
        rows = rows[start:] + rows[:start]
        shuffle = self.play_mode.currentData() == "Random" and len(rows) > 1
        seed = random.randrange(1 << 63) if shuffle else None
        self.active_slot = -1
        if self.audition.play(self.take, self.source, rows, self.wave.cue, seed):
            self.audition_row(0)
            self.wave.set_playing(True)
            self.audition.tick(0)
            self.message.setText(tr("Space to stop"))
        else:
            self.stop()
            self.message.setText(tr("Could not start preview. Check audio output settings."))

    def stop(self):
        self.audition.stop()
        refresh_join = bool(self.play_order) and self.next_row() != self.index
        self.play_order = []
        self.active_slot = 0
        self.now.setText("")
        self.wave.set_playing(False)
        self.wave.show_loop(self.current)
        if refresh_join and not self.closed:
            self.schedule()
        self.show_hint()

    def batch(self, *, all_loops=False):
        check_source(self.source, os.stat(self.take["path"]))
        if not self.verified:
            validate_take(self.take, sf.info(self.take["path"]))
        rows = range(len(self.loops)) if all_loops else sorted(self.kept)
        batch = []
        for i, label in zip(rows, loop_labels(self.default_name, len(rows)), strict=True):
            clip = self.loops[i].clip(self.take, (self.lo, self.hi), self.source)
            clip["label"] = label
            for field in ("id", "position", "bin"):
                clip.pop(field, None)
            batch.append(clip)
        return batch

    def save(self):
        self.save_clips(update=False)

    def update_clip(self):
        self.save_clips(update=True)

    def save_clips(self, *, update):
        if not self.kept or (update and (len(self.kept) != 1 or "id" not in self.take)):
            return
        self.stop()
        try:
            batch = self.batch()
            dialog = ClipNameDialog(self, self.default_name, len(batch), update=update)
            try:
                if not dialog.exec():
                    return
                for clip, label in zip(batch, dialog.labels(), strict=True):
                    clip["label"] = label
            finally:
                dialog.deleteLater()
            check_source(self.source, os.stat(self.take["path"]))
            if update:
                clip, = batch
                values = {key: clip[key] for key in ("loop", "start", "end", "anchor", "label")}
                self.take = self.w.studio.update_clip(self.take, **values)
                self.default_name = clip["label"]
                self.w.clips.sync()
                self.message.setText(tr("Updated {0}", clip['label']))
            else:
                group = current_bin(self.w)
                inserted = self.w.studio.save(batch, group)
                self.w.clips.added(group, inserted)
                self.message.setText(tr("Added {0} to {1}", len(batch), group or tr('Unsorted')))
            if getattr(self.w, "picks", None):
                self.w.picks.populate(self.take["bin"] if update else group)
        except (OSError, ValueError, sqlite3.Error, sf.SoundFileError) as exc:
            self.message.setText(str(exc))

    def send(self):
        self.deliver(drag=False)

    def drag(self, row=None):
        self.deliver(drag=True, row=row)

    def deliver(self, *, drag, row=None):
        self.stop()
        try:
            batch = self.batch(all_loops=True)
            if drag:
                # Preserve the same numbered filename as the full list, even for an unchecked row.
                if row is not None:
                    batch = [batch[row]]
                source = self.table if row is not None else self.drag_button
                done = transfer_clips(self.w, source, batch, True,
                                      options=ExportOptions(template="{label}", subtype="FLOAT"))
            else:
                done = reaper_dialog(self.w, batch, parent=self)
            if done:
                count = len(done)
                message = "{0} {1} loop to DAW" if count == 1 else "{0} {1} loops to DAW"
                self.message.setText(tr(message, tr("Dragged") if drag else tr("Sent"), count))
        except (OSError, ValueError, sqlite3.Error, sf.SoundFileError) as exc:
            self.message.setText(str(exc))

    def shutdown(self):
        if not self.closed:
            self.closed = True
            self.w._settings["loop_maker_geometry"] = bytes(self.saveGeometry().toBase64()).decode("ascii")
            self.inspect_timer.stop()
            self.wave.stop_reads()
            if self.worker:
                self.worker.requestInterruption()
                self.worker.wait()
            self.audition.close()

    def done(self, result):
        self.shutdown()
        super().done(result)
