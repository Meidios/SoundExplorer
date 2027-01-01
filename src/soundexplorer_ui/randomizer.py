"""Dice menu and reversible changes to the current audition, independent of monitor volume."""
import math
from dataclasses import replace

from PySide6.QtCore import QEasingCurve, QPoint, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QPushButton,
    QVBoxLayout,
)

from soundexplorer_core.random_audition import PARAMETERS, Parameters, Shuffle, ranges

from . import motion
from .chrome import button, describe, menu_section
from .i18n import tr
from .icons import menu_icon
from .listening import sync_transport
from .results import TableSelection
from .shortcuts import shortcut_hint
from .studio_controls import DragDoubleSpinBox

TARGETS = {"file": "Random file", "take": "Random take", "parameters": "Randomize parameters"}


class RandomAudition:
    def __init__(self, w):
        self.w = w
        self.files = Shuffle()
        self.takes = Shuffle()
        self.base = self.last = self.previous = None
        self.target = "file"
        self.dialog = None
        w.bRandomMenu.clicked.connect(self.menu)
        w.bRandom.setContextMenuPolicy(Qt.CustomContextMenu)
        w.bRandom.customContextMenuRequested.connect(self.menu)

    @property
    def shuffle(self):
        return self.w._settings.get("random_shuffle", False)

    def menu(self, *_):
        w = self.w
        menu = QMenu(w.bRandom)
        menu_section(menu, tr("Random target"))
        symbols = {"file": "audio_file", "take": "take", "parameters": "adjust"}
        for name, title in TARGETS.items():
            checked = name == self.target
            action = menu.addAction(
                menu_icon("tick" if checked else symbols[name]), tr(title),
                lambda checked=False, key=name: self.choose(key),
            )
            action.setCheckable(True)
            action.setChecked(checked)
            action.setEnabled(name == "file" or (w.player.ok and w.wav.isEnabled()))
        menu_section(menu, tr("Play order"))
        for value, label, symbol in (
            (False, tr("Avoid last pick"), "dice"),
            (True, tr("Shuffle without repeats"), "shuffle"),
        ):
            checked = self.shuffle == value
            action = menu.addAction(
                menu_icon("tick" if checked else symbol), label,
                lambda checked=False, v=value: w._settings.update(random_shuffle=v),
            )
            action.setCheckable(True)
            action.setChecked(checked)
        menu_section(menu, tr("Variation"))
        menu.addAction(menu_icon("settings"), tr("Ranges, locks and presets…"), self.configure)
        self.check_edits()
        menu.addAction(menu_icon("undo"), tr("Previous variation"), self.back).setEnabled(self.previous is not None)
        menu.addAction(menu_icon("reset"), tr("Restore original"), self.restore).setEnabled(self.base is not None)
        menu.exec(w.bRandom.mapToGlobal(QPoint(0, w.bRandom.height())))
        menu.deleteLater()

    def choose(self, key, *, play=True):
        self.target = key
        describe(self.w.bRandom, shortcut_hint(self.w, tr(TARGETS[key]), "random"))
        if play:
            self.play()

    def play(self):
        if self.target == "take":
            self.random_take()
        elif self.target == "parameters":
            self.roll()
        else:
            self.random_file()

    def random_file(self):
        w = self.w
        model = w.tbl.model()
        selected = w.tbl.get_selected_paths()
        current = model.position(selected[0] if len(selected) == 1 else w._loaded_fp)
        index = self.files.pick((w._search.generation, id(model.rows)), len(model.rows), current, self.shuffle)
        if index is not None:
            path = model.rows[index]["path"]
            w.tbl.restore_selection(TableSelection((path,), path))
            w.tbl.scrollTo(w.tbl.currentIndex())
            w._request_preview(True, 0)

    def random_take(self):
        w = self.w
        if not w.player.ok or not w.wav.isEnabled():
            w.statusBar().showMessage(tr("Select one recording first."), 3000)
            return
        w.bTake.setChecked(True)
        browser = w.takes
        if browser.all is None:
            browser.random_pending = True
            return
        current = w.regions.index if browser.automatic else None
        index = self.takes.pick((w._loaded_fp, browser.revision), len(browser.events), current, self.shuffle)
        if index is None:
            browser.no_takes()
        else:
            browser.select(index)

    def capture(self):
        w = self.w
        return Parameters(w.player.speed, round(20 * math.log10(w.player.clip_gain), 10),
                          w.player.options.reverse, tuple(w.eq.bands), w.eq.enabled.isChecked())

    def check_edits(self):
        current = self.capture()
        if self.base and self.last != current:
            self.base = self.base.rebase(self.last, current)
            self.last = current
            self.previous = None
        return current

    def roll(self):
        w = self.w
        if not w.player.ok or not w.wav.isEnabled() or (w.takes.enabled and not w.wav.timeline.selection):
            w.statusBar().showMessage(tr("Select a recording or take first."), 3000)
            return
        current = self.check_edits()
        self.base = self.base or current
        self.previous = current
        self.apply(self.base.roll(current, ranges(w._settings.get("random_ranges"))))

    def back(self):
        current = self.check_edits()
        if self.previous:
            value, self.previous = self.previous, current
            self.apply(value)
        else:
            self.refresh()

    def restore(self, *, play=True):
        self.check_edits()
        if self.base:
            value = self.base
            self.base = self.previous = None
            self.apply(value, play=play)
            self.last = None

    def unload(self):
        if self.base:
            self.restore(play=False)
        self.takes = Shuffle()

    def apply(self, value, *, play=True):
        w = self.w
        before = self.capture()
        if w.player.playing:
            w._stop()
        w.player.speed = value.speed
        w.player.clip_gain = 10 ** (value.gain / 20)
        w.player.configure_monitor(replace(w.player.options, reverse=value.reverse))
        with QSignalBlocker(w.eq.enabled):
            w.eq.enabled.setChecked(value.eq)
        w.eq.bands = list(value.bands)
        w.eq.select(min(w.eq.index, len(value.bands) - 1))
        w.eq.apply()
        sync_transport(w)
        self.last = value
        if play:
            w._play_from((w.wav.timeline.selection or (0,))[0])
            changed = (before.speed != value.speed, before.gain != value.gain,
                       before.reverse != value.reverse, before.eq != value.eq)
            for control, modified in zip((w.pitchLabel, w.bReverse, w.eq.enabled), (changed[0], *changed[2:])):
                if modified:
                    motion.emphasize(control)
            graph = w.eq.graph
            graph.changed_bands.clear()
            graph.changed_bands.update(i for i, band in enumerate(value.bands)
                                       if i >= len(before.bands) or band != before.bands[i])
            if graph.changed_bands:
                graph.emphasis.to(0, motion.CONFIRM_MS, start=1., curve=QEasingCurve.InOutQuad)
            summary = self.summary(value)
            parts = tuple(part for part, modified in zip(summary.split("  ·  "), changed) if modified)
            w.statusBar().showMessage(summary, 4000, highlight=parts)
        self.refresh()

    @staticmethod
    def summary(value):
        direction = tr("Reverse") if value.reverse else tr("Forward")
        return f"{value.semitones:+.2f} st  ·  {value.gain:+.2f} dB  ·  {direction}  ·  EQ {'on' if value.eq else 'off'}"

    def configure(self):
        if not self.dialog:
            self.dialog = RangesDialog(self)
        self.refresh()
        self.dialog.show()
        self.dialog.raise_()

    def refresh(self):
        if self.dialog:
            self.dialog.previous.setEnabled(self.previous is not None)
            self.dialog.original.setEnabled(self.base is not None)
            self.dialog.status.setText(self.summary(self.capture()))


def range_grid(dialog, layout, parameters, changed):
    grid = QGridLayout()
    layout.addLayout(grid)
    for col, text in enumerate((tr("Parameter"), tr("Min"), tr("Max"), tr("Lock"))):
        title = QLabel(text)
        title.setObjectName("secondary")
        grid.addWidget(title, 0, col)
    controls = {}
    for row, (key, (title, suffix, lower, upper, _, _)) in enumerate(parameters.items(), 1):
        title = tr(title)
        grid.addWidget(QLabel(title), row, 0)
        fields = []
        for col, side in enumerate((tr("Minimum"), tr("Maximum")), 1):
            spin = DragDoubleSpinBox()
            spin.setDecimals(0 if key in ("reverse", "chance") else 2)
            spin.setRange(lower, upper)
            spin.setSuffix(suffix)
            spin.setSingleStep(5 if key in ("reverse", "chance") else .5)
            spin.setKeyboardTracking(False)
            spin.setAccessibleName(title if key in ("reverse", "chance") else side + " " + title)
            if key in ("reverse", "chance"):
                if col == 1:
                    spin.setParent(dialog)
                    spin.hide()
                else:
                    grid.addWidget(spin, row, 1, 1, 2)
            else:
                grid.addWidget(spin, row, col)
            spin.valueChanged.connect(lambda _, k=key, i=col: changed(k, i))
            fields.append(spin)
        lock = button("lock", tr("Hold current ") + title.lower(), 28)
        lock.setCheckable(True)
        lock.toggled.connect(lambda _, k=key: changed(k, 0))
        grid.addWidget(lock, row, 3)
        controls[key] = (*fields, lock)
    return controls


class RangesDialog(QDialog):
    def __init__(self, owner):
        super().__init__(owner.w)
        self.owner = owner
        self.settings = owner.w._settings
        self.setWindowTitle(tr("Random audition"))
        self.setWindowFlag(Qt.Tool, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        top = QHBoxLayout()
        layout.addLayout(top)
        self.presets = QComboBox()
        self.presets.addItem(tr("Custom"))
        self.presets.addItem(tr("Default"))
        saved = self.settings.get("random_presets")
        self.saved = dict(saved) if isinstance(saved, dict) else {}
        self.presets.addItems(sorted(self.saved))
        self.presets.activated.connect(self.load_preset)
        top.addWidget(self.presets, 1)
        save = QPushButton(tr("Save as…"))
        save.clicked.connect(self.save_preset)
        top.addWidget(save)
        self.controls = range_grid(self, layout, PARAMETERS, self.changed)
        hint = QLabel(tr("Ranges offset the original. Reverse flips direction. Locks keep the current value."))
        hint.setWordWrap(True)
        hint.setObjectName("secondary")
        layout.addWidget(hint)
        self.status = QLabel()
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        self.original = QPushButton(tr("Restore original"))
        self.previous = QPushButton(tr("Previous"))
        self.roll = QPushButton(tr("Randomize"))
        self.roll.setObjectName("addClip")
        self.roll.setDefault(True)
        self.original.clicked.connect(owner.restore)
        self.previous.clicked.connect(owner.back)
        self.roll.clicked.connect(lambda: owner.choose("parameters"))
        for control in (self.original, self.previous, self.roll):
            actions.addWidget(control)
        self.populate(self.settings.get("random_ranges"))

    def populate(self, saved):
        values = ranges(saved)
        for key, (a, b, locked) in values.items():
            low, high, lock = self.controls[key]
            with QSignalBlocker(low), QSignalBlocker(high), QSignalBlocker(lock):
                low.setValue(a)
                high.setValue(b)
                lock.setChecked(locked)
                low.setEnabled(not locked)
                high.setEnabled(not locked)
        self.settings["random_ranges"] = values

    def changed(self, key, column):
        low, high, lock = self.controls[key]
        if low.value() > high.value():
            if column == 1:
                high.setValue(low.value())
            else:
                low.setValue(high.value())
        low.setEnabled(not lock.isChecked())
        high.setEnabled(not lock.isChecked())
        self.presets.setCurrentIndex(0)
        self.settings["random_ranges"] = {
            name: (a.value(), b.value(), check.isChecked()) for name, (a, b, check) in self.controls.items()
        }

    def load_preset(self, index):
        if index:
            self.populate(self.saved.get(self.presets.itemText(index)) if index > 1 else None)

    def save_preset(self):
        name, ok = QInputDialog.getText(self, tr("Save random preset"), tr("Preset name"))
        name = name.strip()
        if not ok or not name:
            return
        if self.presets.findText(name) >= 0:
            self.status.setText(tr("That name is in use. Choose another name."))
            return
        self.saved[name] = dict(self.settings["random_ranges"])
        self.settings["random_presets"] = self.saved
        self.presets.addItem(name)
        self.presets.setCurrentIndex(self.presets.count() - 1)
