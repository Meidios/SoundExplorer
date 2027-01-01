"""Transport controls, A/B references and audition commands."""
import math
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import QPoint, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtWidgets import QLineEdit, QMenu, QPushButton

from soundexplorer_core.storage import normalize_path

from . import theme
from .chrome import TransportButton, button, describe
from .i18n import tr
from .icons import icon
from .studio_controls import VerticalAdjust


def random_sound(window):
    window.randomizer.play()


def sync_transport(w):
    speed = w.player.speed
    with QSignalBlocker(w.spdSld):
        w.spdSld.setValue(round(speed * 100))
    w.spdLabel.setText(f"{round(speed * 100, 2):g}%")
    w.pitchLabel.setText(f"{round(12 * math.log2(speed), 2):g} st")
    w.bReverse.setChecked(w.player.options.reverse)
    w.bMatch.setChecked(w.player.options.match)


def set_speed(w, value):
    w.player.speed = min(4, max(.01, value))
    sync_transport(w)


def set_flag(w, key, enabled):
    w.player.configure_monitor(replace(w.player.options, **{key: enabled}))
    sync_transport(w)


def reset_transport(window):
    window.player.speed = 1.0
    set_flag(window, "reverse", False)


def toggle_reverse(window):
    set_flag(window, "reverse", not window.player.options.reverse)
    window.statusBar().showMessage(tr("Reverse playback") if window.player.options.reverse else tr("Forward playback"), 3000)


class SpeedReadout(QLineEdit):
    def __init__(self, w, pitch=False):
        super().__init__()
        self.w = w
        self.pitch = pitch
        theme.audio_readout(self)
        title = tr("Varispeed in semitones") if pitch else tr("Speed in percent")
        self.setAccessibleName(title)
        self.setToolTip(title + tr(" · Drag up or down · Wheel by semitone · Double-click to reset"))
        self.setAlignment(Qt.AlignCenter)
        self.setFocusPolicy(Qt.ClickFocus)
        self.setMaxLength(12)
        self.setText("0 st" if pitch else "100%")
        self.returnPressed.connect(self.finish)
        self.adjust_drag = VerticalAdjust(self, lambda: w.player.speed, self.adjust_speed)

    def adjust_speed(self, initial, steps):
        set_speed(self.w, initial * 2 ** (steps / 120) if self.pitch else initial + steps / 100)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        QTimer.singleShot(0, self, self.selectAll)

    def focusOutEvent(self, event):
        if self.isModified():
            self.commit()
        super().focusOutEvent(event)

    def finish(self):
        self.commit()
        self.w._focus_results()

    def commit(self):
        try:
            value = float(self.text().removesuffix(" st").removesuffix("%").replace(",", "."))
            if not math.isfinite(value):
                raise ValueError
            set_speed(self.w, 2 ** (min(value, 24) / 12) if self.pitch else value / 100)
        except ValueError:
            sync_transport(self.w)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            sync_transport(self.w)
            self.w._focus_results()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event):
        semitone_wheel(self.w, event)

    def mouseDoubleClickEvent(self, event):
        set_speed(self.w, 1)
        self.w._focus_results()
        event.accept()


def semitone_wheel(w, event):
    steps = event.angleDelta().y() / 120
    set_speed(w, w.player.speed * 2 ** (steps / 12))
    event.accept()


@dataclass(frozen=True)
class Reference:
    path: str
    database: str
    take: dict | None


class ReferenceButton(QPushButton):
    def __init__(self, window, slot):
        super().__init__(slot)
        self.w = window
        self.slot = slot
        self.reference = None
        self.setObjectName("referenceSlot")
        self.setFixedSize(50, 32)
        self.clear_button = QPushButton(self)
        self.clear_button.setObjectName("clearReference")
        self.clear_button.setIcon(icon("x_mark"))
        self.clear_button.setIconSize(QSize(11, 11))
        self.clear_button.setFixedSize(14, 14)
        self.clear_button.move(self.width() - self.clear_button.width() - 2, 2)
        describe(self.clear_button, tr("Clear {0}", slot))
        self.clear_button.clicked.connect(self.clear)
        self.clicked.connect(self.activate)
        self._refresh()

    def _refresh(self):
        occupied = self.reference is not None
        self.clear_button.setVisible(occupied)
        self.setProperty("assigned", occupied)
        self.style().unpolish(self)
        self.style().polish(self)
        if occupied:
            describe(self, tr("Play {0} · {1}", self.slot, Path(self.reference.path).name))
        else:
            describe(self, tr("Set {0} from selected file", self.slot))
        self.update()

    def clear(self):
        self.reference = None
        self._refresh()

    def capture(self, path=None):
        w = self.w
        if path is None:
            paths = w.tbl.get_selected_paths()
            if len(paths) != 1:
                w.statusBar().showMessage(tr("Select one file to set {0}.", self.slot), 3000)
                return
            path = paths[0]
        # A right-click or a fast selection can precede the new waveform.
        take = w._audition.current_take()
        if take and normalize_path(take["path"]) != normalize_path(path):
            take = None
        model = w.tbl.model()
        database = model.source_for(path)
        row = w.tbl.currentRow()
        if 0 <= row < len(model.rows) and normalize_path(model.rows[row]["path"]) == normalize_path(path):
            database = model.source_for_row(model.rows[row])
        self.reference = Reference(path, database or w.db.path, take)
        self._refresh()

    def activate(self):
        ref = self.reference
        if ref is None:
            self.capture()
        elif ref.take is not None:
            self.w._audition.play_take(ref.take)
        else:
            self.w._audition.play_source(ref.path, ref.database)


def build_audition(w, layout):
    w.bReverse = TransportButton("reverse", tr("Reverse"), tr("Reverse playback"))
    w.bMatch = TransportButton("match", tr("Match"), tr("Loudness match"))
    w.reference_buttons = {slot: ReferenceButton(w, slot) for slot in ("A", "B")}
    for control in (w.bReverse, w.bMatch, *w.reference_buttons.values()):
        layout.addWidget(control)
    for control, key in ((w.bReverse, "reverse"), (w.bMatch, "match")):
        control.setCheckable(True)
        control.clicked.connect(lambda checked, flag=key: set_flag(w, flag, checked))


def build_speed(w, layout):
    w.pitchLabel = SpeedReadout(w, pitch=True)
    w.pitchLabel.setObjectName("digits")
    layout.addWidget(w.pitchLabel)
    w.bSteps = button("collapse", tr("Varispeed presets"), 23)
    layout.addWidget(w.bSteps)
    steps = QMenu(w.bSteps)
    for step in (-24, -12, -7, -5, 0, 5, 7, 12, 24):
        steps.addAction(f"{step:+} st", lambda checked=False, value=step: set_speed(w, 2 ** (value/12)))
    w.bSteps.clicked.connect(lambda: steps.exec(w.bSteps.mapToGlobal(QPoint(0, 0))))
    w.bResetTransport = button("reset", tr("Reset reverse, speed and pitch"), 32)
    w.bResetTransport.clicked.connect(lambda: reset_transport(w))
    layout.addWidget(w.bResetTransport)
