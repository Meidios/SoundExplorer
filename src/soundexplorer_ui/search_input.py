import re

from PySide6.QtCore import (
    QEvent,
    QPoint,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
)
from PySide6.QtWidgets import (
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QStyle,
    QStyledItemDelegate,
)

from . import theme
from .i18n import tr
from .icons import icon


class SuggestionDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        painter.save()
        txt = index.data(Qt.DisplayRole)
        inp = index.data(Qt.UserRole + 1)
        if option.state & QStyle.State_Selected:
            painter.fillRect(option.rect, QColor(theme.selection))
            icon("expand").paint(painter, option.rect.x() + 2, option.rect.center().y() - 7, 14, 14)
        painter.setPen(QColor(theme.colors.ink))
        fm = painter.fontMetrics()
        x, y = option.rect.x() + 18, option.rect.center().y() + (fm.ascent() - fm.descent()) // 2
        width = option.rect.width() - 24
        if count := index.data(Qt.UserRole + 2):
            width -= fm.horizontalAdvance(count) + 12
            painter.drawText(option.rect.adjusted(0,0,-8,0), Qt.AlignRight | Qt.AlignVCenter, count)
        txt = fm.elidedText(txt, Qt.ElideRight, max(1, width))
        if inp and '"' in txt and '"' not in inp:
            # Completion wraps multiword tags in quotes after the user starts typing.
            opening = txt.index('"')
            if txt[:opening] == inp[:opening]:
                inp = inp[:opening] + '"' + inp[opening:]
        if inp and txt.lower().startswith(inp.lower()):
            painter.setPen(QColor(theme.highlight))
            painter.drawText(x, y, txt[: len(inp)])
            x += fm.horizontalAdvance(txt[: len(inp)])
            painter.setPen(QColor(theme.colors.muted))
            painter.drawText(x, y, txt[len(inp) :])
        else:
            painter.drawText(x, y, txt)
        painter.restore()


class SuggestionPopup(QListWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.ToolTip | Qt.FramelessWindowHint)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setMaximumHeight(200)
        self.setAccessibleName(tr("Search suggestions"))
        self.setItemDelegate(SuggestionDelegate(self))
        self.itemClicked.connect(self._on_select)
        self.setFocusPolicy(Qt.NoFocus)

    def _on_select(self, item):
        self.parent().accept_suggestion(item)

    def show_suggestions(self, inp, suggestions):
        if not suggestions:
            self.hide()
            return
        suggestions = suggestions[:10]
        self.setCurrentRow(-1)
        while self.count() > len(suggestions):
            self.takeItem(self.count() - 1)
        for i, s in enumerate(suggestions):
            it = self.item(i) or QListWidgetItem(self)
            it.setText(s)
            it.setToolTip(s)
            it.setData(Qt.UserRole + 1, inp)
            it.setData(Qt.UserRole + 2, None)
        self.setFixedHeight(min(200, self.sizeHintForRow(0) * self.count() + 4))
        p = self.parent()
        if p:
            origin = p.mapToGlobal(QPoint())
            screen = p.screen().availableGeometry()
            below = screen.bottom() + 1 - origin.y() - p.height()
            above = origin.y() - screen.top()
            use_above = below < self.height() and above > below
            self.setFixedHeight(min(self.height(), max(1, above if use_above else below)))
            self.setFixedWidth(min(p.width(), screen.width()))
            x = max(screen.left(), min(origin.x(), screen.right() + 1 - self.width()))
            self.move(x, origin.y() - self.height() if use_above else origin.y() + p.height())
        if not self.isVisible():
            self.show()
            self.raise_()


class SearchInput(QLineEdit):
    requestSuggestions = Signal(str, int)
    escaped = Signal()
    searchCommitted = Signal(str)
    composing = False

    def __init__(self, parent=None):
        super().__init__(parent)
        self.addAction(icon("search"), QLineEdit.LeadingPosition)
        self._popup = SuggestionPopup(self)
        self._pending_matches = False
        self._token = 0
        self.history = []
        self._suggest_timer = QTimer(self)
        self._suggest_timer.setSingleShot(True)
        self._suggest_timer.setInterval(65)
        self._suggest_timer.timeout.connect(self._show_suggestions)
        self.textChanged.connect(self._on_text)

    def dismiss(self):
        self._suggest_timer.stop()
        self._token += 1
        self._pending_matches = False
        self._popup.hide()

    def _on_text(self, txt):
        if not txt or not self.hasFocus() or self.composing or self.cursorPosition() != len(txt):
            self.dismiss()
            return
        self._token += 1
        if self._popup.isVisible():
            # Keep only completions still safe to accept while the worker searches.
            prefix = txt.replace('"', '').casefold()
            matching = [
                item.text() for i in range(self._popup.count())
                if (item := self._popup.item(i)).text().replace('"', '').casefold().startswith(prefix)
                and item.text().casefold() != txt.casefold()
            ]
            self._pending_matches = not matching
            self._popup.setCurrentRow(-1)
            if matching:
                self._popup.show_suggestions(txt, matching)
        self._suggest_timer.start()

    def _show_suggestions(self):
        text = self.text()
        if not self.hasFocus() or self.cursorPosition() != len(text):
            return
        if text.count('"') % 2:
            start = text.rfind('"')
        else:
            match = re.search(r'[^\s|,，"]+$', text)
            if not match:
                self.dismiss()
                return
            start = match.start() + int(match.group().startswith("-"))
        self._head = text[:start]
        self._fragment = text[start:].lstrip('"')
        if self._fragment:
            self.requestSuggestions.emit(self._fragment, self._token)
        else:
            self.dismiss()

    def show_matches(self, token, values):
        if self.composing or token != self._token or not self.hasFocus() or self.cursorPosition() != len(self.text()):
            return
        text = self.text()
        matches = {q.casefold(): q for q in self.history if q.casefold().startswith(text.casefold())}
        for word in values:
            if not word.casefold().startswith(self._fragment.casefold()):
                continue
            if any(c in word for c in " |,，") or text[len(self._head) :].startswith('"'):
                word = f'"{word}"'
            query = self._head + word
            matches.setdefault(query.casefold(), query)
        matches.pop(text.casefold(), None)
        self._pending_matches = False
        self._popup.show_suggestions(text, list(matches.values()))

    def accept_suggestion(self, item):
        if self._pending_matches:
            return
        self.setText(item.text())
        self.dismiss()

    def event(self, event):
        if self.composing and event.type() in (QEvent.KeyPress, QEvent.ShortcutOverride):
            # Candidate selection belongs to the input method. Do not submit, change focus or audition.
            if event.type() == QEvent.ShortcutOverride or event.key() in (
                Qt.Key_Return,
                Qt.Key_Enter,
                Qt.Key_Escape,
                Qt.Key_Tab,
                Qt.Key_Backtab,
                Qt.Key_Space,
                Qt.Key_Up,
                Qt.Key_Down,
                Qt.Key_Left,
                Qt.Key_Right,
            ):
                event.accept()
                return True
        if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Tab and self._popup.isVisible() and not self._pending_matches:
            self.accept_suggestion(self._popup.currentItem() or self._popup.item(0))
            return True
        return super().event(event)

    def inputMethodEvent(self, event):
        self.composing = bool(event.preeditString())
        if self.composing:
            self.dismiss()
        super().inputMethodEvent(event)

    def keyPressEvent(self, e):
        if self._popup.isVisible() and not self._pending_matches:
            if e.key() == Qt.Key_Down:
                self._popup.setCurrentRow(min(self._popup.currentRow() + 1, self._popup.count() - 1))
                return
            if e.key() == Qt.Key_Up:
                self._popup.setCurrentRow(max(self._popup.currentRow() - 1, 0))
                return
            if e.key() in (Qt.Key_Return, Qt.Key_Enter):
                it = self._popup.currentItem()
                if it:
                    self.accept_suggestion(it)
                    return
        if e.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.dismiss()
            self.searchCommitted.emit(self.text())
            self.escaped.emit()
            return
        if e.key() == Qt.Key_Escape:
            visible = self._popup.isVisible()
            self.dismiss()
            if not visible:
                self.escaped.emit()
            return
        super().keyPressEvent(e)

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        self.composing = False
        self.dismiss()
