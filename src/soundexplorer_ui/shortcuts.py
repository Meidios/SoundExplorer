"""Window commands, their active bindings and widget-local gestures."""

from collections import Counter
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication, QWidget

from .controls import PlaybackShortcut
from .i18n import tr


@dataclass
class Binding:
    group: str
    label: str
    key: str
    command: str = ""
    default: str = ""


# Widget-local gestures never participate in window shortcut collisions.
GESTURES = (
    ("Workspace", "Activate a focused button, folder or history item", "Enter"),
    ("Workspace", "Move between controls", "Tab / Shift+Tab"),
    ("Results", "Move selection", "Up / Down"),
    ("Clips", "Delete selected clips", "Delete"),
    ("Clips", "Rename the selected clip", "F2"),
    ("Search", "Navigate suggestions", "Up / Down"),
    ("Search", "Accept suggestion", "Tab"),
    ("Search", "Accept selection or submit text", "Enter"),
    ("Search", "Dismiss suggestions or focus results", "Esc"),
    ("Waveform", "Clear the selection", "Click / Esc"),
    ("Waveform", "Select in the upper 80%, transfer from the bottom 20%", "Drag"),
    ("Waveform", "Draw a new selection anywhere", "Shift+drag"),
    ("Waveform", "Zoom at pointer", "Wheel"),
    ("Waveform", "Pan", "Shift+wheel"),
    ("Waveform", "Vertical zoom", "Ctrl+wheel"),
)
MOUSE_KEYS = {Qt.BackButton: "Mouse 4", Qt.ForwardButton: "Mouse 5"}


def mouse_key(event):
    button = MOUSE_KEYS.get(event.button())
    if not button:
        return ""
    modifiers = event.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier | Qt.AltModifier)
    return QKeySequence(modifiers.value).toString(QKeySequence.PortableText) + button


class MouseShortcuts(QObject):
    """Only dispatch side buttons inside this workspace, before a child consumes the click."""

    def configure(self, shortcuts):
        self.shortcuts = shortcuts
        app = QApplication.instance()
        if shortcuts:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() not in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            return False
        if not isinstance(obj, QWidget) or obj.window() is not self.parent():
            return False
        shortcut = self.shortcuts.get(mouse_key(event))
        if (
            not shortcut
            or not shortcut.isEnabled()
            or QApplication.activeModalWidget()
            or QApplication.activePopupWidget()
        ):
            return False
        shortcut.activated.emit()
        return True


def valid_key(key):
    if not isinstance(key, str) or len(key) > 64:
        return False
    if key in {"Space", "Tab", "Shift+Tab", "Backtab", "Return", "Enter", "Esc", "Del", "Up", "Down", "Alt+F4"}:
        return False
    if not key:
        return True
    if key.endswith(tuple(MOUSE_KEYS.values())):
        return key.partition("Mouse ")[0] in (
            "",
            "Ctrl+",
            "Alt+",
            "Shift+",
            "Ctrl+Alt+",
            "Ctrl+Shift+",
            "Alt+Shift+",
            "Ctrl+Alt+Shift+",
        )
    sequence = QKeySequence(key, QKeySequence.PortableText)
    return sequence.count() == 1 and sequence.toString(QKeySequence.PortableText) == key


def bind_shortcuts(window):
    from .clip_panel import toggle_clips
    from .listening import random_sound, toggle_reverse
    from .spotting import add_picks

    window.spaceShortcut = PlaybackShortcut(window, window._space_toggle)
    window.spaceShortcut.setWhatsThis(tr("Play or stop outside text fields"))
    window.spaceShortcut.setProperty("group", tr("Playback"))
    commands = [
        (tr("Playback"), "next_region", "Right", tr("Next detected region"), lambda: window.regions.next()),
        (
            tr("Playback"),
            "previous_region",
            "Left",
            tr("Restart region, press twice for previous"),
            lambda: window.regions.previous(),
        ),
        (tr("Playback"), "reverse", "Ctrl+Shift+R", tr("Reverse playback"), lambda: toggle_reverse(window)),
        (tr("Playback"), "random", "Ctrl+Shift+Space", tr("Random audition"), lambda: random_sound(window)),
        (tr("Clips"), "add_clip", "Ctrl+B", tr("Add clip"), lambda: add_picks(window)),
        (tr("Clips"), "edit_clip", "Ctrl+Shift+C", tr("Add clip and edit"), lambda: add_picks(window, True)),
        (tr("Clips"), "show_clips", "Ctrl+Shift+B", tr("Toggle Clips panel"), lambda: toggle_clips(window)),
        (
            tr("Search"),
            "search",
            "Ctrl+F",
            tr("Focus search and select text"),
            lambda: (window.inp.setFocus(), window.inp.selectAll()),
        ),
        (tr("Search"), "similar", "Shift+F", tr("Sort by similarity to selected sound"), window._shortcut_search_by_similarity),
        (tr("Search"), "similar_all", "Ctrl+Shift+F", tr("Similarity in All Databases"), window._similarity_all),
        (tr("Results"), "collection", "C", tr("Add selection to collection"), window._shortcut_add_collection),
        (tr("Results"), "metadata", "Ctrl+M", tr("Edit metadata"), window._open_metadata_editor),
        (tr("Results"), "ucs", "Ctrl+U", tr("Open UCS categories"), window._open_ucs),
        (tr("Workspace"), "new_tab", "Ctrl+T", tr("Open browse tab"), lambda: window._add_tab(tr("Browse"))),
        (tr("Workspace"), "close_tab", "Ctrl+W", tr("Close current tab"), window._close_current_tab),
    ]
    for i in range(9):
        commands.append(
            (
                tr("Layouts"),
                f"layout_{i + 1}",
                f"F{i + 1}",
                tr("Load layout {0}", i + 1),
                lambda idx=i: window._quick_load_layout(idx),
            )
        )
    window.commandShortcuts = {}
    for group, command, key, description, callback in commands:
        shortcut = QShortcut(QKeySequence(key), window, callback)
        shortcut.setWhatsThis(description)
        shortcut.setProperty("group", group)
        shortcut.setProperty("defaultKey", key)
        shortcut.setObjectName(command)
        window.commandShortcuts[command] = shortcut
        if key in ("Right", "Left"):
            shortcut.setAutoRepeat(False)
    window.mouseShortcuts = MouseShortcuts(window)
    apply_shortcuts(window)


def apply_shortcuts(window):
    from .chrome import describe

    saved = window._settings.get("shortcut_keys")
    keys = {}
    for name, shortcut in window.commandShortcuts.items():
        value = saved.get(name) if isinstance(saved, dict) else None
        keys[name] = value if valid_key(value) else shortcut.property("defaultKey")
    # A damaged or older configuration must not disable two commands by assigning the same key.
    if any(count > 1 for key, count in Counter(keys.values()).items() if key):
        keys = {name: shortcut.property("defaultKey") for name, shortcut in window.commandShortcuts.items()}
    mouse_bindings = {}
    for name, shortcut in window.commandShortcuts.items():
        key = keys[name]
        mouse = key.endswith(tuple(MOUSE_KEYS.values()))
        shortcut.setProperty("mouseKey", key if mouse else "")
        shortcut.setKey(QKeySequence() if mouse else QKeySequence(key, QKeySequence.PortableText))
        if mouse:
            mouse_bindings[key] = shortcut
    window.mouseShortcuts.configure(mouse_bindings)
    for control, label, command in (
        (window.bNewTab, tr("New tab"), "new_tab"),
        (window.inp, tr("Search files"), "search"),
        (window.bReverse, tr("Reverse playback"), "reverse"),
        (window.bRandom, tr("Play a random result · Open the menu for takes or parameters"), "random"),
    ):
        describe(control, shortcut_hint(window, label, command))
    if hasattr(window, "randomizer"):
        window.randomizer.choose(window.randomizer.target, play=False)
    defaults = all(keys[f"layout_{i}"] == f"F{i}" for i in range(1, 10))
    describe(window.bSaveLayout, tr("Workspace layouts (F1–F9)") if defaults else tr("Workspace layouts"))
    window.clips.update_add_hint()


def active_key(shortcut):
    return shortcut.property("mouseKey") or shortcut.key().toString(QKeySequence.PortableText)


def shortcut_hint(window, label, command, *, menu=False):
    shortcut = getattr(window, "commandShortcuts", {}).get(command)
    key = active_key(shortcut) if shortcut and shortcut.isEnabled() else ""
    if not key:
        return label
    return f"{label}\t{key}" if menu else f"{label} ({key})"


def bindings(window):
    rows = []
    for shortcut in window.findChildren(QShortcut):
        if not shortcut.isEnabled():
            continue
        group = shortcut.property("group") or tr("Workspace")
        label = shortcut.whatsThis() or tr("Unnamed command")
        default = shortcut.property("defaultKey")
        if default:
            rows.append(Binding(group, label, active_key(shortcut), shortcut.objectName(), default))
        else:
            rows.extend(
                Binding(group, label, seq.toString(QKeySequence.PortableText))
                for seq in shortcut.keys()
                if not seq.isEmpty()
            )
    return rows


def shortcut_rows(window):
    commands = bindings(window)
    counts = Counter(row.key for row in commands if row.key)
    rows = [(row.key, row.label, counts[row.key] > 1) for row in commands]
    rows.extend((tr(key), f"{tr(group)} · {tr(label)}", False) for group, label, key in GESTURES)
    return rows
