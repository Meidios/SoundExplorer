"""Shared controls for modal audio editors."""
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QApplication, QDoubleSpinBox, QPushButton, QSpinBox


class VerticalAdjust(QObject):
    """Leave clicks and horizontal text selection to the native editor."""
    def __init__(self, edit, get_value, adjust):
        super().__init__(edit)
        self.get_value = get_value
        self.adjust = adjust
        self.start = None
        edit.installEventFilter(self)

    def eventFilter(self, edit, event):
        kind = event.type()
        if kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton and not edit.isReadOnly():
            self.start = event.globalPosition()
            self.initial = self.get_value()
            self.dragging = False
        elif self.start is not None and kind == QEvent.MouseMove and event.buttons() & Qt.LeftButton:
            delta = self.start - event.globalPosition()
            if not self.dragging:
                if abs(delta.x()) > abs(delta.y()) and abs(delta.x()) >= QApplication.startDragDistance():
                    self.start = None
                    return False
                if abs(delta.y()) < QApplication.startDragDistance():
                    return False
                self.dragging = True
                self.previous_cursor = edit.cursor()
                edit.setCursor(Qt.SizeVerCursor)
            self.adjust(self.initial, round(delta.y() / 5))
            return True
        elif self.start is not None and kind in (QEvent.MouseButtonRelease, QEvent.Hide, QEvent.UngrabMouse):
            if self.dragging:
                edit.setCursor(self.previous_cursor)
            self.start = None
        return False


def _vertical_steps(spin):
    return VerticalAdjust(spin.lineEdit(), spin.value,
                          lambda value, steps: spin.setValue(value + steps * spin.singleStep()))


class DragDoubleSpinBox(QDoubleSpinBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.adjust_drag = _vertical_steps(self)


class DragSpinBox(QSpinBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.adjust_drag = _vertical_steps(self)


def numeric(low, high, digits=0, suffix=""):
    spin = DragDoubleSpinBox()
    spin.setDecimals(digits)
    spin.setRange(low, high)
    spin.setSuffix(suffix)
    spin.setKeyboardTracking(False)
    return spin


def action(label, callback):
    control = QPushButton(label)
    control.setAutoDefault(False)
    control.clicked.connect(callback)
    return control
