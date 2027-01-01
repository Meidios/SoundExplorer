"""Controls shared by the single and multiple loop workflows."""
from html import escape

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import signal_graphics, theme
from .i18n import tr
from .icons import icon
from .studio_controls import DragDoubleSpinBox


class LoopValue(DragDoubleSpinBox):
    """Keep sub-tenth values from source frames intact during focus and step changes."""

    def __init__(self, low, high, suffix):
        super().__init__()
        self.setKeyboardTracking(False)
        self.setDecimals(9)
        self.setRange(low, high)
        self.setSuffix(suffix)
        self.setSingleStep(0.1)

    def textFromValue(self, value):
        return f"{value:.1f}"

    def valueFromText(self, text):
        if text == self.textFromValue(self.value()) + self.suffix() and not self.lineEdit().isModified():
            return self.value()
        return super().valueFromText(text)


class FadeValue(LoopValue):
    """Show whole milliseconds without quantizing the underlying source frames."""

    def __init__(self, maximum):
        super().__init__(0, maximum, " ms")
        self.setSingleStep(1)

    def textFromValue(self, value):
        return str(int(value + 0.5))

    def wheelEvent(self, event):
        # Keep Qt's accumulation of partial wheel ticks and pending text edits.
        self.setSingleStep(1 if event.modifiers() & Qt.ShiftModifier else 10)
        try:
            super().wheelEvent(event)
        finally:
            self.setSingleStep(1)


class FindLoopsButton(QPushButton):
    def paintEvent(self, event):
        super().paintEvent(event)
        if theme.signal and self.isEnabled() and self.width() >= self.sizeHint().width() + 64:
            with QPainter(self) as painter:
                theme.paint_stripes(painter, self.width() - 8, 6, self.height() - 12, theme.SIGNAL_INK)


class _CandidateNumber(QStyledItemDelegate):
    def paint(self, painter, option, index):
        if not theme.signal:
            return super().paint(painter, option, index)
        # Preserve the checkbox and focus indicator. Only replace the numeric label.
        item = QStyleOptionViewItem(option)
        self.initStyleOption(item, index)
        style = item.widget.style()
        rect = style.subElementRect(QStyle.SE_ItemViewItemText, item, item.widget)
        text, item.text = item.text, ""
        style.drawControl(QStyle.CE_ItemViewItem, item, painter, item.widget)
        selected = bool(item.state & QStyle.State_Selected)
        if not signal_graphics.number_chip(painter, rect, text, inverted=selected, center=True):
            super().paint(painter, option, index)

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if theme.signal:
            size.setWidth(size.width() + 12)
        return size


class LoopTable(QTableWidget):
    dragRequested = Signal(int)

    def __init__(self):
        super().__init__(0, 5)
        self.setItemDelegateForColumn(0, _CandidateNumber(self))
        self.setDragDropMode(QTableWidget.DragOnly)
        self._drag_row = -1

    def paintEvent(self, event):
        super().paintEvent(event)
        if theme.signal:
            with QPainter(self.viewport()) as painter:
                if not self.rowCount():
                    signal_graphics.standby(painter, self.viewport().rect(), caption=False)
                else:
                    theme.paint_emblem(self, painter)

    def mousePressEvent(self, event):
        # Playback can advance the current row before the drag threshold is met.
        self._drag_row = self.indexAt(event.position().toPoint()).row() if event.button() == Qt.LeftButton else -1
        super().mousePressEvent(event)

    def startDrag(self, actions):
        row, self._drag_row = self._drag_row, -1
        if 0 <= row < self.rowCount():
            self.dragRequested.emit(row)


class LoopEditBar(QWidget):
    """Keep both groups on one line whenever they fit at the current font size."""

    def __init__(self, cuts, fade):
        super().__init__()
        # The spin buttons already reserve their own space beside the text editor.
        self.setStyleSheet("QAbstractSpinBox { padding-right: 4px; }")
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        cuts.setSpacing(4)
        fade.setSpacing(4)
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSizeConstraint(QLayout.SetNoConstraint)
        line.addLayout(cuts)
        line.addLayout(fade)

    def single_row_width(self):
        return sum(self.layout().itemAt(i).minimumSize().width() for i in range(2)) + theme.INSET

    def resizeEvent(self, event):
        super().resizeEvent(event)
        line = self.layout()
        left, right = (line.itemAt(i).minimumSize().width() for i in range(2))
        self.setMinimumWidth(max(left, right))
        space = event.size().width() - self.single_row_width()
        compact = space < 0
        line.setSpacing(theme.GAP if compact else theme.INSET)
        line.setDirection(QHBoxLayout.TopToBottom if compact else QHBoxLayout.LeftToRight)
        line.setStretch(0, 0 if compact else left + space // 2)
        line.setStretch(1, 0 if compact else right + space // 2)


def loop_labels(base, count):
    return [base] if count == 1 else [f"{base}_{i:02}" for i in range(1, count + 1)]


class ClipNameDialog(QDialog):
    """Ask once for the base name. The preview and the saved labels use the same strings."""

    def __init__(self, parent, default, count, *, update=False):
        super().__init__(parent)
        self.default, self.count = default, count
        self.setWindowTitle(tr("Update Clip") if update else tr("Add Clip") if count == 1 else tr("Add {0} Clips", count))
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        layout.setSpacing(theme.GAP)
        title = QLabel(tr("Clip name") if count == 1 else tr("Base name"))
        layout.addWidget(title)
        self.name = QLineEdit()
        self.name.setPlaceholderText(default)
        if update:
            self.name.setText(default)
            self.name.selectAll()
        self.name.setAccessibleName(title.text())
        title.setBuddy(self.name)
        layout.addWidget(self.name)
        if count > 1:
            self.preview = QTextEdit()
            self.preview.setReadOnly(True)
            self.preview.setAccessibleName(tr("Clip names in table order"))
            self.preview.setFixedHeight(min(count, 8) * self.fontMetrics().lineSpacing() + 26)
            layout.addWidget(self.preview)
            self.name.textChanged.connect(self.refresh)
            self.refresh()
        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.name.setFocus()

    def labels(self):
        return loop_labels(self.name.text().strip() or self.default, self.count)

    def refresh(self):
        typed = self.name.text().strip()
        lines = [
            f'{escape(typed)}<span style="color:{theme.colors.disabled}">{escape(label[len(typed):])}</span>'
            for label in self.labels()
        ]
        self.preview.setHtml('<div style="white-space:pre-wrap">' + '<br>'.join(lines) + '</div>')


class DragButton(QPushButton):
    """A drag handle with the same keyboard and focus styling as the other actions."""

    requested = Signal()

    def __init__(self):
        super().__init__()
        self.setAutoDefault(False)
        self.setIcon(icon("grip"))
        self.setCursor(Qt.OpenHandCursor)
        self.setToolTip(tr("Drag all listed loops together onto a DAW track"))
        self.origin = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.origin = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.origin is not None and event.buttons() & Qt.LeftButton:
            if (event.position().toPoint() - self.origin).manhattanLength() >= QApplication.startDragDistance():
                self.origin = None
                self.setDown(False)
                self.requested.emit()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self.origin = None
        super().mouseReleaseEvent(event)
