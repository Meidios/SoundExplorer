import re

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QTextEdit,
)

from . import motion, theme
from .icons import icon, renderer


class SettingsAction(QPushButton):
    """Activate the focused command with Enter, even when Save is the dialog default."""

    def __init__(self, title, symbol=None):
        super().__init__(title)
        self.setAutoDefault(False)
        self.setMinimumHeight(29)
        if symbol:
            self.setIcon(icon(symbol))

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Enter, Qt.Key_Return) and not event.modifiers():
            if not event.isAutoRepeat():
                self.click()
            return
        super().keyPressEvent(event)


class AccentCheckBox(QCheckBox):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mark = motion.Tween(self)
        self.clicked.connect(lambda: self.mark.to(0, 80, start=1.))

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.checkState() != Qt.Checked or not self.isEnabled():
            return
        option = QStyleOptionButton()
        self.initStyleOption(option)
        rect = self.style().subElementRect(QStyle.SE_CheckBoxIndicator, option, self)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(theme.highlight if not self.isDown() else theme.colors.ink))
            radius = 0 if theme.signal else 3
            painter.drawRoundedRect(rect, radius, radius)
            painter.setOpacity(1 - .6 * self.mark.level)
            renderer("tick", theme.colors.background).render(painter, QRectF(rect))


class ElidedLabel(QLabel):
    """Transport metadata must never determine the minimum window width."""

    def __init__(self):
        super().__init__()
        self._full = ""
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(0)

    def setText(self, text):
        self._full = text
        self.setToolTip(text)
        self.setAccessibleName(text)
        self._fit()

    def _fit(self):
        super().setText(self.fontMetrics().elidedText(self._full, Qt.ElideMiddle, self.contentsRect().width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


_TAKE_SUFFIX = re.compile(r"(?:take|tk)[ _-]*\d+(?:[._-][^.]+)?\.[^.]+$", re.I)


def elide_filename(text, metrics, width):
    if metrics.horizontalAdvance(text) <= width:
        return text
    match = _TAKE_SUFFIX.search(text)
    if match:
        suffix = match.group()
        space = width - metrics.horizontalAdvance(suffix)
        if space >= metrics.horizontalAdvance("…"):
            return (metrics.elidedText(text[: match.start()], Qt.ElideRight, space) or "…") + suffix
        return suffix if space >= 0 else metrics.elidedText(text, Qt.ElideLeft, width)
    return metrics.elidedText(text, Qt.ElideMiddle, width)


class FileSummary(ElidedLabel):
    """Prioritize the take over format information when the preview is narrow."""

    _suffix = ""

    def set_file(self, name, rate, channels):
        self._suffix = f"  ·  {rate / 1000:g} kHz  ·  {channels}"
        self.setText(name + self._suffix)

    def _fit(self):
        metrics = self.fontMetrics()
        available = self.contentsRect().width()
        name = self._full.removesuffix(self._suffix)
        suffix = self._suffix if name != self._full else ""
        space = available - metrics.horizontalAdvance(suffix)
        if space < min(metrics.horizontalAdvance(name), 22 * metrics.averageCharWidth()):
            suffix = ""
            space = available
        QLabel.setText(self, elide_filename(name, metrics, space) + suffix)


class PlaybackShortcut(QShortcut):
    def __init__(self, window, toggle):
        super().__init__(QKeySequence(Qt.Key_Space), window)
        self.setAutoRepeat(False)
        self._toggle = toggle
        self.activated.connect(self._activate)

    def _activate(self):
        focus = QApplication.focusWidget()
        if QApplication.activePopupWidget() or QApplication.activeModalWidget():
            return
        if isinstance(focus, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)) and not focus.isReadOnly():
            return
        self._toggle()
