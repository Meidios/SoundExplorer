"""Settings shortcut browser and in-window binding editor."""

from collections import Counter, defaultdict

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .controls import SettingsAction
from .i18n import tr
from .icons import icon
from .shortcuts import GESTURES, Binding, bindings, mouse_key, valid_key


def text_label(text, name):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setObjectName(name)
    label.setWordWrap(True)
    return label


def key_alias(key):
    return {"Del": tr("Delete"), "Return": "Enter", "Shift+Backtab": "Shift+Tab"}.get(key, key)


class Recorder(QFrame):
    """Only the focused recorder accepts combinations. Text editing stays native elsewhere."""

    recorded = Signal(str)

    def __init__(self):
        super().__init__()
        self.setObjectName("keyRecorder")
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName(tr("Record shortcut"))
        self.setMinimumHeight(60)
        self.display = QLabel()
        self.display.setAlignment(Qt.AlignCenter)
        self.display.setObjectName("recordedKey")
        self.display.setAttribute(Qt.WA_TransparentForMouseEvents)
        QVBoxLayout(self).addWidget(self.display)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            event.ignore()
            return
        if event.isAutoRepeat() or event.key() in (Qt.Key_Shift, Qt.Key_Control, Qt.Key_Alt, Qt.Key_Meta, Qt.Key_AltGr):
            return
        key = QKeySequence(event.keyCombination()).toString(QKeySequence.PortableText)
        if key:
            self.recorded.emit(key)

    def mousePressEvent(self, event):
        self.setFocus()
        key = mouse_key(event)
        if key:
            self.recorded.emit(key)

    def wheelEvent(self, event):
        modifiers = event.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier | Qt.AltModifier)
        self.recorded.emit(QKeySequence(modifiers.value).toString(QKeySequence.PortableText) + "wheel")
        event.accept()


class ShortcutEditor(QFrame):
    def __init__(self, page, owner, binding=None):
        super().__init__(page.window())
        self.page = page
        self.owner = owner
        self.binding = binding
        self.setObjectName("shortcutOverlay")
        self.setGeometry(self.parentWidget().rect())
        self.parentWidget().installEventFilter(self)
        panel = QFrame()
        panel.setObjectName("shortcutDialog")
        panel.setFixedWidth(
            min(self.width() - 40, max(400, self.fontMetrics().horizontalAdvance(tr("Press a shortcut")) + 120))
        )
        wrapper = QVBoxLayout(self)
        wrapper.addWidget(panel, 0, Qt.AlignCenter)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        layout.addWidget(text_label(binding.label if binding else tr("Find by key"), "supportTitle"))
        self.pad = Recorder()
        self.pad.display.setText(tr("Press a shortcut"))
        self.pad.recorded.connect(self.record)
        layout.addWidget(self.pad)
        hint = (
            tr("Use a key combination or click Mouse 4 or 5 here.")
            if binding
            else tr("Press a shortcut or scroll the wheel here.")
        )
        layout.addWidget(text_label(hint, "secondary"))
        self.warning = text_label("", "warning")
        self.warning.hide()
        layout.addWidget(self.warning)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        if binding:
            clear = SettingsAction(tr("Clear"))
            clear.clicked.connect(lambda: self.record(""))
            buttons.addWidget(clear)
        buttons.addStretch()
        cancel = SettingsAction(tr("Cancel"))
        cancel.clicked.connect(self.dismiss)
        buttons.addWidget(cancel)
        if binding:
            self.confirm = SettingsAction(tr("Assign"))
            self.confirm.clicked.connect(self.commit)
            self.confirm.setEnabled(False)
            buttons.addWidget(self.confirm)
        self.window().body.setEnabled(False)
        self.show()
        self.raise_()
        self.pad.setFocus(Qt.OtherFocusReason)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Resize:
            self.setGeometry(obj.rect())
        return False

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.dismiss()
        else:
            super().keyPressEvent(event)

    def record(self, key):
        if not self.binding:
            self.page.find_key(key_alias(key))
            self.dismiss()
            return
        if key in ("Return", "Enter") and self.confirm.isEnabled():
            self.commit()
            return
        message = self.page.conflict(self.binding, key)
        self.warning.setText(message)
        self.warning.setVisible(bool(message))
        self.pad.display.setText(key or tr("Unassigned"))
        self.pending = key
        self.confirm.setEnabled(not message)
        self.pad.setFocus()

    def commit(self):
        self.binding.key = self.pending
        self.page.refresh()
        self.dismiss()

    def dismiss(self):
        dialog = self.window()
        dialog.removeEventFilter(self)
        dialog.body.setEnabled(True)
        self.hide()
        self.deleteLater()
        focus = self.owner if self.binding and self.owner.isVisible() else self.page.search
        focus.setFocus(Qt.OtherFocusReason)
        if focus is self.page.search:
            focus.selectAll()
        else:
            self.page.ensureWidgetVisible(focus)


class ShortcutPage(QScrollArea):
    changed = Signal()

    def __init__(self, window):
        super().__init__()
        self.setObjectName("settingsScroll")
        self.setWidgetResizable(True)
        self.header = QWidget(self)
        header = QHBoxLayout(self.header)
        header.setContentsMargins(13, 4, 13, 10)
        header.setSpacing(8)
        self.search = QLineEdit()
        self.search.setObjectName("keySearch")
        self.search.setPlaceholderText(tr("Search commands or shortcuts"))
        self.search.setAccessibleName(tr("Search shortcuts"))
        self.search.addAction(icon("search"), QLineEdit.LeadingPosition)
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumHeight(31)
        self.search.installEventFilter(self)
        header.addWidget(self.search, 1)
        find = SettingsAction(tr("Find by key"), "keyboard")
        find.clicked.connect(lambda: ShortcutEditor(self, find))
        header.addWidget(find)
        contents = QWidget()
        contents.setObjectName("preferencesPage")
        layout = QVBoxLayout(contents)
        layout.setContentsMargins(13, 0, 13, 14)
        layout.setSpacing(14)
        self.warning = text_label("", "warning")
        layout.addWidget(self.warning)
        self.empty = text_label(tr("No matching shortcuts"), "secondary")
        self.empty.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.empty)
        self.commands = bindings(window)
        self.groups = defaultdict(list)
        for row in self.commands:
            self.groups[row.group].append(row)
        for group, label, key in GESTURES:
            self.groups[tr(group)].append(Binding(tr(group), tr(label), tr(key)))
        self.sections = {}
        self.rows = []
        for name, group in self.groups.items():
            section = QWidget()
            box = QVBoxLayout(section)
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(6)
            heading = QHBoxLayout()
            heading.addWidget(text_label(name, "supportHeading"), 1)
            reset = SettingsAction(tr("Reset group"), "reset")
            reset.setAccessibleName(tr("Reset ") + name + tr(" shortcuts"))
            reset.setVisible(any(row.command for row in group))
            reset.clicked.connect(lambda checked=False, rows=group: self.restore(rows))
            heading.addWidget(reset)
            box.addLayout(heading)
            card = QWidget()
            card.setObjectName("preferencesCard")
            card.setAccessibleName(name)
            grid = QVBoxLayout(card)
            grid.setContentsMargins(16, 9, 16, 9)
            grid.setSpacing(4)
            for row in group:
                item = QWidget()
                line = QHBoxLayout(item)
                line.setContentsMargins(0, 2, 0, 2)
                label = text_label(row.label, "shortcutCommand")
                line.addWidget(label, 1)
                if row.command:
                    key = SettingsAction(row.key)
                    key.setObjectName("keyBinding")
                    key.clicked.connect(lambda checked=False, r=row, b=key: ShortcutEditor(self, b, r))
                else:
                    key = QLabel(row.key)
                    key.setObjectName("fixedKey")
                    key.setToolTip(tr("Fixed shortcut"))
                    key.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    key.setMinimumHeight(28)
                line.addWidget(key)
                grid.addWidget(item)
                self.rows.append((row, item, label, key))
            box.addWidget(card)
            layout.addWidget(section)
            self.sections[name] = section, reset
        layout.addStretch()
        self.setWidget(contents)
        self.exact = False
        self.search.textChanged.connect(self.filter_text)
        self.refresh()

    def resizeEvent(self, event):
        height = self.header.sizeHint().height()
        self.header.setGeometry(0, 0, self.viewport().width(), height)
        if self.viewportMargins().top() != height:
            self.setViewportMargins(0, height, 0, 0)
        super().resizeEvent(event)

    def eventFilter(self, obj, event):
        if obj is self.search and event.type() == QEvent.KeyPress:
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                return True
            if event.key() == Qt.Key_Escape and self.search.text():
                self.search.clear()
                return True
        return super().eventFilter(obj, event)

    def overrides(self):
        return {r.command: r.key for r in self.commands if r.command and r.key != r.default}

    def conflict(self, row, key):
        if not valid_key(key):
            return tr("Reserved shortcut. Choose another key or a mouse side button.")
        for other in self.commands:
            if key and row is not other and key == other.key:
                return tr("Already assigned to {0}. Clear that binding first.", other.label)
        return ""

    def restore(self, group):
        for row in group:
            if row.command:
                owner = next((r for r in self.commands if r.group != row.group and r.key == row.default), None)
                if owner:
                    self.warning.setText(tr("{0} is assigned to {1}. Clear that binding first.", row.default, owner.label))
                    self.warning.show()
                    self.verticalScrollBar().setValue(0)
                    return
        for row in group:
            if row.command:
                row.key = row.default
        self.refresh()

    def refresh(self):
        counts = Counter(r.key for r in self.commands if r.key)
        conflicts = sorted(key for key, count in counts.items() if count > 1)
        self.warning.setText(tr("Conflicting window shortcuts  ·  ") + ", ".join(conflicts) if conflicts else "")
        self.warning.setVisible(bool(conflicts))
        for row, _, label, key in self.rows:
            if row.command:
                key.setText(row.key or tr("Unassigned"))
                key.setAccessibleName(tr("Change {0}, {1}", row.label, key.text()))
                key.setToolTip(tr("Change shortcut for {0}", row.label))
            label.setObjectName("warning" if row in self.commands and row.key in conflicts else "shortcutCommand")
            label.style().polish(label)
        for name, (_, reset) in self.sections.items():
            reset.setEnabled(any(row.command and row.key != row.default for row in self.groups[name]))
        self.filter_rows()
        self.changed.emit()

    def filter_text(self):
        self.exact = False
        self.filter_rows()
        self.verticalScrollBar().setValue(0)

    def find_key(self, key):
        self.search.setText(key)
        self.exact = True
        self.filter_rows()
        self.verticalScrollBar().setValue(0)

    def filter_rows(self):
        query = self.search.text().strip().casefold()
        visible = set()
        for row, item, _, key in self.rows:
            if self.exact:
                match = query in key_alias(row.key).casefold().split(" / ")
            else:
                match = query in f"{row.group} {row.label} {key.text()}".casefold()
            item.setVisible(match)
            if match:
                visible.add(row.group)
        for name, (section, _) in self.sections.items():
            section.setVisible(name in visible)
        self.empty.setVisible(not visible)
