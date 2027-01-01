"""Clips mixer and non-destructive variation browser."""
import math
import random
import sqlite3
from pathlib import Path

from PySide6.QtCore import QEvent, QSignalBlocker, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from soundexplorer_core.layers import (
    MODES,
    PARAM_KEYS,
    RULES,
    align_batch,
    audible,
    composition,
    layer,
    roll_layer,
    timeline,
)
from soundexplorer_core.monitor import Monitor
from soundexplorer_core.processing import Processing
from soundexplorer_core.source_identity import SourceIdentity
from soundexplorer_services.layer_mix import MixSource, export_layers, inspect_source, relink
from soundexplorer_services.layer_pools import PoolContext, resolve, variations

from . import theme
from .batch import run_job
from .chrome import button, describe, menu_section
from .controls import ElidedLabel
from .delivery import combo, reaper_layers_dialog
from .i18n import tr
from .icons import menu_icon
from .layer_options import LayerExport, Picker, PoolDialog, RulesDialog, edit_eq
from .loop_preview import PreviewSession
from .studio_controls import action, numeric


def saved_set(parent, studio):
    entries = studio.layer_sets()
    if not entries:
        return None
    rows = [(f"{kind} · {name}   {date} UTC  #{key}", key) for key, kind, name, date in entries]
    key = Picker(parent, tr("Open preset or results"), rows).choice()
    if key:
        return next(name for k, _, name, _ in entries if k == key), studio.load_layers(key)


def prepare_layers(clips, rules, worker):
    items = []
    issues = []
    for i, clip in enumerate(clips, 1):
        worker.check()
        try:
            stat, _ = inspect_source(clip)
            version = list(SourceIdentity.from_stat(stat))
        except (ValueError, OSError, RuntimeError) as exc:
            version = None
            issues.append(f"L{i} · {exc}")
        items.append(layer(clip, version, rules))
    return items, issues


def _prepare(clips, rules, worker):
    items, issues = prepare_layers(clips, rules, worker)
    return composition(items), issues


def open_layers(w, items=(), parent=None):
    parent = parent or w
    if w._preview.pending:
        w.statusBar().showMessage(tr("Wait for the waveform to load before opening layers."), 4000)
        return
    issues = []
    if items:
        rules = w._settings.get("random_ranges")
        result = run_job(parent, tr("Read layer sources"), lambda worker: _prepare(items, rules, worker))
        if not result:
            return
        preset, issues = result
        name, data = items[0]["label"], dict(preset=preset, results=None)
    else:
        saved = saved_set(parent, w.studio)
        if not saved:
            return
        name, data = saved
    dialog = Layers(w, name, **data, parent=parent)
    try:
        if issues:
            dialog.message.setText("  ·  ".join(issues))
        dialog.exec()
    finally:
        dialog.shutdown()
        dialog.deleteLater()


def layer_actions(menu, w, items, parent):
    from .create import create_actions

    menu_section(menu, tr("Create"))
    create_actions(menu, w, items, parent)
    menu_section(menu, tr("Layer presets"))
    create = menu.addAction(menu_icon("layers"), tr("Layers && Variations…"), lambda: open_layers(w, items, parent))
    create.setEnabled(2 <= len(items) <= 8)
    create.setToolTip(tr("Select 2 to 8 Clips"))
    saved = menu.addAction(menu_icon("folder_open"), tr("Open preset or results…"), lambda: open_layers(w, parent=parent))
    saved.setEnabled(bool(w.studio.layer_sets()))


def _table(columns, stretch, height):
    table = QTableWidget(0, len(columns))
    table.setHorizontalHeaderLabels(columns)
    table.setSelectionBehavior(QTableWidget.SelectRows)
    table.setSelectionMode(QTableWidget.SingleSelection)
    table.setEditTriggers(QTableWidget.NoEditTriggers)
    table.setShowGrid(False)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(theme.ROW)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    table.horizontalHeader().setSectionResizeMode(stretch, QHeaderView.Stretch)
    table.setMinimumHeight(height)
    return table


def _line(layout, *widgets):
    row = QHBoxLayout()
    row.setSpacing(theme.GAP)
    for widget in widgets:
        if widget is None:
            row.addStretch()
        elif isinstance(widget, str):
            row.addWidget(QLabel(widget))
        else:
            row.addWidget(widget)
    layout.addLayout(row)


def _peak(level):
    if not level:
        return tr("Peak —")
    return f"{tr('OVER · ') if level > 1 else ''}{20 * math.log10(level):+.1f} dBFS"


def _width(control, sample):
    control.setFixedWidth(control.fontMetrics().horizontalAdvance(sample) + 43)


class Layers(QDialog):
    def __init__(self, w, name, preset, results=None, parent=None):
        super().__init__(parent or w)
        self.w = w
        self.setWindowTitle(tr("Layers & Variations"))
        self.resize(970, 686)
        self.closed = False
        self.history = []
        self.serial = 0
        self.source = None
        self.reading = True
        self.scenes = [preset, *(results or [])]
        self.origin = preset
        self.kept = set(range(1, len(self.scenes)))
        self.row = 1 if results else 0
        self.index = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*([theme.INSET] * 4))
        layout.setSpacing(theme.GAP)
        self.play_button = button("play", tr("Play · Space"))
        self.stop_button = button("stop", tr("Stop preview"))
        self.play_button.clicked.connect(self.play)
        self.stop_button.clicked.connect(self.stop)
        self.listen = combo(["B · Mix", "Layer only", "A · Before"])
        self.listen.currentIndexChanged.connect(self.switch)
        self.master = numeric(-60, 12, 1, " dB")
        self.lead = numeric(0, 60000, 1, " ms")
        self.tail = numeric(0, 60000, 1, " ms")
        _width(self.master, "-60.0 dB")
        _width(self.lead, "60000.0 ms")
        _width(self.tail, "60000.0 ms")
        self.rate = combo((44100, 48000, 88200, 96000, 192000))
        for control, title in ((self.master, tr("Master gain · mix and stems")), (self.lead, tr("Silence before the earliest onset")),
                               (self.tail, tr("Silence after the last layer")), (self.rate, tr("Mix sample rate · Hz"))):
            describe(control, title)
        for field in (self.master, self.lead, self.tail):
            field.valueChanged.connect(self.bus_changed)
        self.rate.currentIndexChanged.connect(self.bus_changed)
        self.peak = QLabel(_peak(0))
        self.peak.setFont(theme.numeric_font(self))
        self.peak.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.peak.setMinimumWidth(self.peak.fontMetrics().horizontalAdvance(tr("OVER · +12.0 dBFS")))
        _line(layout, self.play_button, self.stop_button, self.listen, None, tr("Master"), self.master, tr("Lead"), self.lead,
              tr("Tail"), self.tail, self.rate, self.peak)
        self.table = _table([tr("Layer"), tr("Clip"), tr("Sync"), tr("Gain"), tr("Speed"), tr("Offset"), tr("Pan"), tr("State"), tr("Pool")], 1, 124)
        describe(self.table, tr("Layers · double-click to hear one layer"))
        layout.addWidget(self.table, 5)
        self.table.currentCellChanged.connect(self.select_layer)
        self.table.cellDoubleClicked.connect(lambda *_: self.play_layer())
        self.fields = {
            "anchor": numeric(0, 1), "gain": numeric(-120, 48, 2, " dB"), "speed": numeric(1, 400, 2, " %"),
            "offset": numeric(-10000, 10000, 2, " ms"), "pan": numeric(-100, 100, 1, " %"),
        }
        for key, field in self.fields.items():
            field.setAccessibleName(key)
            field.valueChanged.connect(lambda v, k=key: self.edit(k, v))
        describe(self.fields["anchor"], tr("Sync point · absolute source frame"))
        for field, sample in zip(self.fields.values(), ("0000000000", "-120.00 dB", "400.00 %", "-10000.00 ms", "-100.0 %")):
            _width(field, sample)
        self.flags = {}
        for key, title in (("locked", tr("Lock")), ("mute", tr("Mute")), ("solo", tr("Solo")), ("vary", tr("Vary")), ("reverse", tr("Reverse"))):
            flag = QCheckBox(title)
            flag.toggled.connect(lambda v, k=key: self.edit(k, v))
            self.flags[key] = flag
        describe(self.flags["vary"], tr("Include this layer in random rolls and batch replacements"))
        self.eq = action("EQ…", self.equalizer)
        _line(layout, tr("Sync"), self.fields["anchor"], tr("Gain"), self.fields["gain"], tr("Speed"), self.fields["speed"],
              tr("Offset"), self.fields["offset"], tr("Pan"), self.fields["pan"], None, self.flags["reverse"], self.eq)
        self.choose = action(tr("Clip…"), self.choose_clip)
        self.relink_button = action(tr("Relink…"), self.relink)
        self.pool = action(tr("Pool…"), self.configure_pool)
        self.replace = action(tr("Replace"), self.replace_clip)
        self.ranges = action(tr("Ranges…"), self.configure_rules)
        self.parameter = QComboBox()
        self.parameter.addItem(tr("All parameters"), None)
        for key, (title, *_) in RULES.items():
            self.parameter.addItem(tr(title), key)
        self.roll = action(tr("Roll"), self.reroll)
        self.undo = action(tr("Undo"), self.undo_change)
        describe(self.undo, tr("Undo layer edit or generation · Ctrl+Z"))
        _line(layout, self.flags["locked"], self.flags["mute"], self.flags["solo"], self.flags["vary"], None,
              self.choose, self.relink_button, self.pool, self.replace, None, self.ranges, self.parameter, self.roll, self.undo)
        self.mode = combo(MODES)
        self.count = numeric(1, 128)
        self.seed = numeric(0, 2**31 - 1)
        self.limit = numeric(0, 1000, 1, " %")
        _width(self.count, "128")
        _width(self.seed, "2147483647")
        _width(self.limit, "1000.0 %")
        self.limit.setSpecialValueText(tr("Off"))
        describe(self.limit, tr("Max duration difference from the preset mix before batch alignment"))
        self.unique = QCheckBox(tr("Skip similar"))
        self.generate = action(tr("Generate"), self.create_batch)
        describe(self.generate, tr("Generate from the preset row, keeping the current batch in Undo"))
        _line(layout, self.mode, tr("Count"), self.count, tr("Seed"), self.seed, tr("Length ±"), self.limit, self.unique, None,
              self.generate)
        self.results = _table([tr("Keep"), tr("Mix"), tr("Seed"), tr("Playing layers"), tr("Sync"), tr("Length"), tr("Sources")], 6, 104)
        describe(self.results, tr("Preset and variations · double-click to play, check results to collect"))
        self.results.currentCellChanged.connect(self.select_mix)
        self.results.itemChanged.connect(self.check)
        self.results.cellDoubleClicked.connect(lambda _, col: self.play_mix() if col else None)
        layout.addWidget(self.results, 4)
        self.message = ElidedLabel()
        layout.addWidget(self.message)
        self.name = QLineEdit(name)
        describe(self.name, tr("Preset, results and WAV name"))
        self.save = action(tr("Save preset"), self.save_preset)
        self.collect = action(tr("Collect kept"), self.collect_kept)
        self.export = action(tr("Export WAV…"), self.export_wav)
        self.reaper = action(tr("REAPER…"), self.send_reaper)
        _line(layout, tr("Name"), self.name, self.save, self.collect, self.export, self.reaper, action(tr("Close"), self.reject))
        self.audition = PreviewSession(w, self)
        QShortcut(QKeySequence.Undo, self, self.undo_change)
        self.table.installEventFilter(self)
        self.results.installEventFilter(self)
        self.load_generation()
        self.refresh()
        self.message.setText(tr("Double-click a layer to hear it alone. Generate from Preset, then check the mixes to keep."))

    @property
    def scene(self):
        return self.scenes[self.row]

    @property
    def item(self):
        return self.scene["layers"][self.index]

    def load_generation(self):
        preset = self.scenes[0]
        self.seed.setValue(preset["seed"])
        self.count.setValue(preset["count"])
        self.mode.setCurrentIndex(self.mode.findData(preset["mode"]))
        self.unique.setChecked(preset["unique"])
        self.limit.setValue(preset["duration"])

    def settings(self, scene):
        return dict(scene, seed=int(self.seed.value()), count=int(self.count.value()), mode=self.mode.currentData(),
                    unique=self.unique.isChecked(), duration=self.limit.value(), alignment=None)

    def refresh(self):
        self.reading = True
        with QSignalBlocker(self.results):
            self.results.setRowCount(len(self.scenes))
            for i, scene in enumerate(self.scenes):
                items = scene["layers"]
                active = audible(items)
                sync = duration = "—"
                if active:
                    plan = timeline(scene)
                    sync = f"{plan.anchor} fr"
                    duration = f"{plan.frames / scene['rate']:.3f} s"
                names = "  ·  ".join(items[j]["label"] for j in active)
                values = ("", tr("Var {0:03d}", i) if i else tr("Preset"), str(scene["seed"]),
                          "   ".join(str(j + 1) for j in active), sync, duration, names)
                for column, text in enumerate(values):
                    cell = QTableWidgetItem(text)
                    if column == 0 and i:
                        cell.setCheckState(Qt.Checked if i in self.kept else Qt.Unchecked)
                    cell.setToolTip(text)
                    self.results.setItem(i, column, cell)
            self.results.setCurrentCell(self.row, 1)
        self.show_layers()
        self.reading = False
        self.refresh_kept()

    def show_layers(self):
        self.reading = True
        scene = self.scene
        for control, key in ((self.master, "master"), (self.lead, "lead"), (self.tail, "tail")):
            control.setValue(scene[key])
        self.rate.setCurrentText(str(scene["rate"]))
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(scene["layers"]))
            for i, item in enumerate(scene["layers"]):
                flags = [title for key, title in (("locked", tr("Lock")), ("solo", "S"), ("mute", "M"),
                                                   ("reverse", tr("Rev")), ("loop", tr("Loop"))) if item.get(key)]
                if not item["present"]:
                    flags.append(tr("Skip"))
                if not item["vary"] and not item["locked"]:
                    flags.append(tr("Fixed"))
                if item["processing"]["bands"]:
                    flags.append("EQ")
                if item["version"] is None:
                    flags.append(tr("Offline"))
                values = (str(i + 1), item["label"], str(item["anchor"]), f"{item['gain']:+.2f} dB",
                          f"{100 * item['speed']:.2f} %", f"{item['offset']:+.2f} ms", f"{item['pan']:+.1f} %",
                          " · ".join(flags), tr(item["pool"]["kind"]))
                for col, text in enumerate(values):
                    cell = QTableWidgetItem(text)
                    cell.setToolTip(f"{item['path']}\n{item['start']} – {item['end']} · {item['rate']} Hz")
                    self.table.setItem(i, col, cell)
            self.table.setCurrentCell(self.index, 1)
        self.show_item()

    def show_item(self):
        self.reading = True
        item = self.item
        locked = item["locked"]
        self.fields["anchor"].setRange(item["start"], item["end"] - 1)
        for key, field in self.fields.items():
            field.setValue(item[key] * (100 if key == "speed" else 1))
            field.setEnabled(not locked)
        for key, flag in self.flags.items():
            flag.setChecked(item[key])
            flag.setEnabled(not locked or key in ("locked", "mute", "solo"))
        for control in (self.eq, self.choose, self.pool, self.replace, self.ranges):
            control.setEnabled(not locked)
        self.parameter.setEnabled(not locked and item["vary"])
        self.roll.setEnabled(self.parameter.isEnabled())
        self.undo.setEnabled(bool(self.history))
        self.listen.model().item(2).setEnabled(bool(self.history and self.history[-1][1] == self.row))
        if not self.listen.model().item(2).isEnabled() and self.listen.currentIndex() == 2:
            self.listen.setCurrentIndex(0)
        self.reading = False


    def select_layer(self, row, *_):
        if row >= 0 and not self.reading:
            self.index = row
            self.show_item()
            if self.listen.currentIndex() == 1 and self.playing():
                self.play()

    def select_mix(self, row, *_):
        if row >= 0 and not self.reading and row != self.row:
            self.row = row
            with QSignalBlocker(self.listen):
                self.listen.setCurrentIndex(0)
            self.show_layers()
            self.refresh_kept()
            if self.playing():
                self.play()

    def check(self, cell):
        if cell.column() == 0 and cell.row() > 0:
            if cell.checkState() == Qt.Checked:
                self.kept.add(cell.row())
            else:
                self.kept.discard(cell.row())
            self.refresh_kept()

    def refresh_kept(self):
        self.collect.setEnabled(bool(self.kept))
        self.collect.setText(tr("Collect kept ({0})", len(self.kept)))
        self.export.setEnabled(not self.row or bool(self.kept))
        self.export.setText(tr("Export kept…") if self.row else tr("Export preset…"))

    def remember(self):
        self.history.append((self.scenes, self.row, self.index, self.kept.copy(), self.origin, self.serial))
        self.history = self.history[-32:]

    def undo_change(self):
        if not self.history:
            return
        self.scenes, self.row, self.index, self.kept, self.origin, self.serial = self.history.pop()
        self.after_edit(tr("Undid the last change."))

    def after_edit(self, message="", play=False):
        with QSignalBlocker(self.listen):
            if self.listen.currentIndex() == 2:
                self.listen.setCurrentIndex(0)
        self.refresh()
        self.message.setText(message)
        if play or self.playing():
            self.play()

    def update_item(self, item, *, play=False, randomize=False):
        if item == self.item:
            if randomize:
                self.serial += 1
                self.message.setText(tr("No change. Check the selected range or lock."))
            return
        items = list(self.scene["layers"])
        items[self.index] = item
        scene = dict(self.scene, layers=items, alignment=None)
        try:
            if audible(items):
                timeline(scene)
        except ValueError as exc:
            self.message.setText(str(exc))
            self.show_item()
            return
        self.remember()
        if randomize:
            self.serial += 1
        self.scenes = self.scenes.copy()
        self.scenes[self.row] = scene
        if self.row == 0:
            self.origin = scene
        if self.row:
            self.scenes[1:] = align_batch(self.scenes[1:])
        self.after_edit(play=play)

    def edit(self, key, value):
        if self.reading:
            return
        if key == "speed":
            value /= 100
        if key == "anchor":
            value = int(value)
        item = dict(self.item, **{key: value})
        if key in PARAM_KEYS:
            item["base"] = dict(item["base"], **{key: value})
        self.update_item(item)

    def bus_changed(self, *_):
        if self.reading:
            return
        changes = dict(master=self.master.value(), rate=self.rate.currentData(), lead=self.lead.value(),
                       tail=self.tail.value(), alignment=None)
        scenes = [dict(scene, **changes) for scene in self.scenes]
        try:
            if audible(scenes[0]["layers"]):
                timeline(scenes[0])
            scenes[1:] = align_batch(scenes[1:])
        except ValueError as exc:
            self.show_layers()
            self.message.setText(str(exc))
            return
        self.remember()
        self.scenes = scenes
        self.origin = dict(self.origin, **changes)
        self.after_edit(tr("Master, rate, lead and tail apply to the entire batch."))

    def choose_clip(self):
        clips = list(self.w.studio.picks(None))
        rows = [(f"{clip['bin'] or tr('Unsorted')} · {clip['label']}   {clip['start']} – {clip['end']}", i)
                for i, clip in enumerate(clips)]
        index = Picker(self, tr("Choose Clip"), rows).choice()
        if index is None:
            return
        old = self.item
        result = run_job(self, tr("Read Clip"), lambda worker: inspect_source(clips[index]))
        if result:
            from soundexplorer_core.layers import with_source

            item = with_source(old, clips[index], list(SourceIdentity.from_stat(result[0])))
            self.update_item(item, play=True)

    def relink(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("Relink matching source in this set"), str(Path(self.item["path"]).parent))
        if not path:
            return
        original = self.item
        scenes = [*self.scenes, self.origin]

        def link(worker):
            result = []
            for scene in scenes:
                items = []
                for item in scene["layers"]:
                    worker.check()
                    if item["path"] == original["path"] and item["version"] == original["version"]:
                        item = relink(item, path)
                    items.append(item)
                result.append(dict(scene, layers=items))
            return result

        updated = run_job(self, tr("Relink layers"), link)
        if updated:
            self.remember()
            self.scenes, self.origin = updated[:-1], updated[-1]
            self.after_edit(tr("Relinked matching sources in this set. Save a new preset or collect the results to keep it."))

    def equalizer(self):
        settings = edit_eq(self, self.item)
        if settings is not None:
            self.edit("processing", settings)

    def configure_rules(self):
        dialog = RulesDialog(self, self.item)
        if dialog.exec():
            self.edit("rules", dialog.values())
        dialog.deleteLater()

    def configure_pool(self):
        dialog = PoolDialog(self, self.w, self.item)
        if dialog.exec():
            self.edit("pool", dialog.values())
        dialog.deleteLater()

    def context(self, items):
        w = self.w
        ids = {item["pool"]["collection"] for item in items if item["pool"]["kind"] == "Collection"}
        groups = {key: w.coldb.get_collection_paths(key) for key in ids}
        settings = {key: value for key, value in w._settings.items() if key.startswith(("region_", "take_", "similarity_"))}
        return PoolContext(tuple(map(str, w._databases())), list(w.studio.picks(None)), groups,
                           settings, w.coldb.path, w._wave_store.take_cache)

    def replace_clip(self):
        item = self.item
        context = self.context([item])
        seed = int(self.seed.value()) + self.serial
        result = run_job(self, tr("Replace layer"), lambda worker: resolve(item, context, worker, seed, limit=1))
        if not result:
            return
        choices, reason = result
        if not choices:
            self.message.setText(tr("Kept layer {0} · {1}", self.index + 1, reason))
            return
        self.update_item(choices[0], play=True, randomize=True)

    def reroll(self):
        rng = random.Random(int(self.seed.value()) + self.serial)
        item = roll_layer(self.item, rng, self.parameter.currentData())
        self.update_item(item, play=True, randomize=True)

    def create_batch(self):
        preset = self.settings(self.scenes[0])
        context = self.context(preset["layers"]) if preset["mode"] != MODES[0] else None
        result = run_job(self, tr("Generate variations"), lambda worker: variations(preset, context, worker))
        if not result:
            return
        batch, warnings = result
        if not batch:
            self.message.setText("  ·  ".join(warnings))
            return
        self.remember()
        self.origin = preset
        self.scenes = [preset, *batch]
        self.row = 1
        self.kept = set(range(1, len(self.scenes)))
        with QSignalBlocker(self.listen):
            self.listen.setCurrentIndex(0)
        self.after_edit("  ·  ".join(warnings) or tr("Generated {0} mixes from seed {1}.", len(batch), preset['seed']))

    def save_set(self, preset, results=None):
        try:
            self.w.studio.save_layers(self.name.text(), preset, results)
            self.message.setText(tr("Preset saved.") if results is None else tr("Collected {0} mixes.", len(results)))
        except (ValueError, sqlite3.Error) as exc:
            self.message.setText(str(exc))

    def save_preset(self):
        self.save_set(self.settings(self.scenes[0]))

    def collect_kept(self):
        self.save_set(self.origin, [self.scenes[i] for i in sorted(self.kept)])

    def export_wav(self):
        scenes = [self.scenes[i] for i in sorted(self.kept)] if self.row else [self.scene]
        dialog = LayerExport(self, len(scenes), self.scene["rate"])
        if dialog.exec():
            options = dialog.values()
            result = run_job(self, tr("Export layers"), lambda worker: export_layers(scenes, *options, worker))
            if result:
                paths, level = result
                self.peak.setText(_peak(level))
                self.message.setText(tr("Exported {0} WAV files · Source references in {1}", len(paths) - 1, paths[-1]))
        dialog.deleteLater()

    def send_reaper(self):
        scenes = [self.scenes[i] for i in sorted(self.kept)] if self.row else [self.scene]
        reaper_layers_dialog(self.w, scenes)

    def play_layer(self):
        with QSignalBlocker(self.listen):
            self.listen.setCurrentIndex(1)
        self.play()

    def play_mix(self):
        with QSignalBlocker(self.listen):
            self.listen.setCurrentIndex(0)
        self.play()

    def switch(self, *_):
        if not self.reading and self.playing():
            self.play()

    def playing(self):
        return self.audition.player and self.audition.player.playing

    def play(self):
        self.audition.stop()
        scene = self.scene
        mode = self.listen.currentIndex()
        if mode == 2 and self.history:
            previous, row, *_ = self.history[-1]
            scene = previous[row]
        try:
            self.source = MixSource(scene, self.index if mode == 1 else None)
        except ValueError as exc:
            self.message.setText(str(exc))
            return
        p = self.audition.borrow(self.tick)
        p.configure_monitor(Monitor())
        p.processing = Processing()
        p.speed = 1.0
        p.clip_gain = 1.0
        p.loop = False
        self.peak.setText(_peak(0))
        if p.load(tr("Layer mix"), file_info=self.source, reader_factory=self.source.open) and p.play(0):
            self.message.setText(f"{self.listen.currentText()} · {self.source.frames / self.source.samplerate:.3f} s")
        else:
            self.message.setText(tr("Could not start layer preview. Check the audio device in Settings."))

    def tick(self, *_):
        if self.source:
            self.peak.setText(_peak(self.source.peak))
            if self.source.error:
                self.message.setText(self.source.error)

    def stop(self):
        if self.sender() is self.audition.player and self.playing():
            return
        self.audition.stop()
        self.tick()

    def toggle(self):
        if self.playing():
            self.stop()
        else:
            self.play()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Space and not event.modifiers():
            if obj is self.results and self.results.currentColumn() == 0:
                return False
            if not event.isAutoRepeat():
                self.toggle()
            return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Space and not event.modifiers():
            if not event.isAutoRepeat():
                self.toggle()
            return
        super().keyPressEvent(event)

    def shutdown(self):
        if not self.closed:
            self.closed = True
            self.audition.close()

    def done(self, result):
        self.shutdown()
        super().done(result)
