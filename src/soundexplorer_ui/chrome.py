"""Main-window frame, commands and contextual operation feedback."""

import sys

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QSize, Qt, QTimer
from PySide6.QtGui import QAccessible, QAccessibleAnnouncementEvent, QColor, QIcon, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QProgressBar,
    QProxyStyle,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOptionMenuItem,
    QWidget,
    QWidgetAction,
)

from . import motion, theme
from .controls import ElidedLabel
from .i18n import tr
from .icons import icon
from .motion import ActionButton, ToggleIndicatorButton, bind_menu
from .shortcuts import shortcut_hint
from .ui_text import draw_ui_label
from .workspace import adapt_workspace


def announce(widget, text):
    if text and QAccessible.isActive():
        QAccessible.updateAccessibility(QAccessibleAnnouncementEvent(widget, text))


def describe(control, label):
    control.setAccessibleName(label)
    control.setToolTip(label)
    return control


def button(symbol, label, size=32):
    control = describe(ActionButton(), label)
    control.setFlat(True)
    control.setIcon(icon(symbol))
    control.setIconSize(QSize(18, 18))
    control.setFixedSize(size, size)
    return control


class TransportButton(ToggleIndicatorButton):
    def __init__(self, symbol, label, tooltip):
        super().__init__()
        self.setIconSize(QSize(20, 20))
        self.setFlat(True)
        self.compact = True
        self.setMinimumWidth(36)
        self.setFixedHeight(36)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.set_command(symbol, label, tooltip)

    def sizeHint(self):
        return QSize(36 if self.compact else self.label_width(), 36)

    def label_width(self):
        return max(76, self.fontMetrics().horizontalAdvance(max((tr("Pause"), self.label), key=len)) + 42)

    def set_compact(self, compact, width=36):
        self.compact = compact
        self.setMinimumWidth(width)
        self.setMaximumWidth(width if compact else self.label_width())
        self.setText("" if compact else self.label)
        self.updateGeometry()

    def set_command(self, symbol, label, tooltip):
        self.label = label
        describe(self, tooltip)
        self.setIcon(icon(symbol, on_accent=symbol in ("play", "pause")))
        self.setText("" if self.compact else label)
        self.setProperty("playing", symbol == "pause")
        self.style().unpolish(self)
        self.style().polish(self)


class VolumeReadout(QLabel):
    """Show the current level above the slider without taking space in the transport."""

    def __init__(self, panel, slider):
        super().__init__(panel)
        self.slider = slider
        self.setObjectName("volumeReadout")
        theme.audio_readout(self)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAlignment(Qt.AlignCenter)
        self.hide()
        self.timer = QTimer(self, interval=700, singleShot=True)
        self.timer.timeout.connect(self.hide)
        slider.sliderPressed.connect(self._show_level)
        slider.valueChanged.connect(self._show_level)
        slider.sliderReleased.connect(self.timer.start)
        slider.installEventFilter(self)
        slider.parentWidget().installEventFilter(self)

    def _show_level(self):
        self.setText(f"{self.slider.value()}%")
        if not self.slider.isVisible():
            return
        self.ensurePolished()
        metrics = self.fontMetrics()
        self.resize(metrics.horizontalAdvance("100%") + 16, metrics.height() + 6)
        self._place()
        self.show()
        self.raise_()
        if self.slider.isSliderDown():
            self.timer.stop()
        else:
            self.timer.start()

    def _place(self):
        origin = self.slider.mapTo(self.parentWidget(), self.slider.rect().topLeft())
        self.move(origin.x() + (self.slider.width() - self.width()) // 2, origin.y() - self.height() - 5)

    def eventFilter(self, obj, event):
        if self.isVisible():
            if event.type() in (QEvent.Move, QEvent.Resize):
                self._place()
            elif event.type() == QEvent.Hide:
                self.hide()
        return super().eventFilter(obj, event)


class Feedback(QLabel):
    """A single click-through notice, outside the workspace layouts."""

    def __init__(self, workspace, sidebar):
        super().__init__(workspace)
        self.setObjectName("toast")
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setTextFormat(Qt.PlainText)
        self.setIndent(0)
        self.setWordWrap(True)
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self._dismiss)
        self._opacity = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._opacity)
        self._fade = motion.Tween(self, self._progress, done=self._settled)
        self._highlight = motion.Tween(self)
        self._parts = ()
        self._leaving = False
        self.hide()
        self.message = ""
        self.sidebar = sidebar
        sidebar.installEventFilter(self)
        workspace.installEventFilter(self)

    def eventFilter(self, obj, event):
        if self.message and event.type() in (QEvent.Resize, QEvent.FontChange, QEvent.Show, QEvent.Hide):
            self._place()
        return super().eventFilter(obj, event)

    def _place(self):
        parent = self.parentWidget()
        margin = 12
        limit = max(1, min(480, parent.width() - 2 * margin))
        metrics = self.fontMetrics()
        insets = self.contentsMargins()
        padding = insets.left() + insets.right() + 4
        # Keep even a single long filename within the notice.
        available = max(1, limit - padding)
        lines = []
        for line in self.message.splitlines():
            lines.append(" ".join(metrics.elidedText(word, Qt.ElideMiddle, available) for word in line.split(" ")))
        self.setText("\n".join(lines))
        width = min(limit, max((metrics.horizontalAdvance(line) for line in lines), default=0) + padding)
        height = self.heightForWidth(width)
        bottom = parent.height() - margin
        if self.sidebar.isHidden() or margin + width > self.sidebar.width():
            bottom -= theme.TRANSPORT
        self._top = max(margin, bottom - height)
        self.setGeometry(margin, self._top, width, height)

    def _progress(self, value):
        self._opacity.setOpacity(value)
        if not self._leaving:
            self.move(self.x(), self._top + round(4 * (1 - value)))

    def _dismiss(self):
        self._leaving = True
        self._fade.to(0, 100)

    def _settled(self):
        if self._leaving:
            self.clearMessage()

    def currentMessage(self):
        return self.message

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self._highlight.level or not self._parts:
            return
        fm = self.fontMetrics()
        bounds = self.contentsRect()
        if fm.horizontalAdvance(self.text()) > bounds.width():
            return
        with QPainter(self) as painter:
            for part in self._parts:
                pos = self.text().find(part)
                if pos >= 0:
                    x = bounds.x() + fm.horizontalAdvance(self.text()[:pos])
                    painter.fillRect(x, bounds.center().y() - fm.height() // 2, fm.horizontalAdvance(part),
                                     fm.height(), motion.accent(.34 * self._highlight.level))

    def showMessage(self, message, timeout=3000, *, highlight=()):
        if not message:
            self.clearMessage()
            return
        enter = self.isHidden()
        self._leaving = False
        self._parts = highlight
        self.message = message
        self.setAccessibleName(message)
        self.ensurePolished()
        self._place()
        self.show()
        self.raise_()
        if enter:
            self._fade.to(1, 120, start=0.)
        else:
            self._fade.snap(1)
        if highlight:
            self._highlight.to(0, 240, start=1., curve=QEasingCurve.InQuad)
        else:
            self._highlight.stop()
        announce(self, message)
        self.timer.start(timeout or 3000)

    def clearMessage(self):
        self.timer.stop()
        self._fade.stop()
        self._highlight.stop()
        self._parts = ()
        self._leaving = False
        self.message = ""
        self.hide()


class TaskProgress(QProgressBar):
    def paintEvent(self, event):
        super().paintEvent(event)
        if theme.signal and self.maximum() > self.minimum():
            # Mask only the gaps. The native fill still represents the worker count.
            with QPainter(self) as p:
                for x in range(7, self.width() - 2, 8):
                    p.fillRect(x, 1, 2, self.height() - 2, QColor(theme.colors.surface))


class TaskRow(QWidget):
    def __init__(self):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 0, 0)
        self.text = ElidedLabel()
        self.progress = TaskProgress()
        self.progress.setFixedHeight(10)
        self.progress.setTextVisible(False)
        self.progress.setMaximumWidth(180)
        self.progress.setMinimumWidth(50)
        self.cancel = button("x_mark", tr("Cancel task"), 28)
        self.cancel.clicked.connect(self.request_cancel)
        layout.addWidget(self.text, 2)
        layout.addWidget(self.progress, 1)
        layout.addWidget(self.cancel)
        self.owner = None
        self._pending = None
        self._progress_timer = QTimer(self, singleShot=True, interval=80)
        self._progress_timer.timeout.connect(self._flush_progress)
        self.hide()

    def _flush_progress(self):
        if self._pending:
            label, done, total = self._pending
            self._pending = None
            self._display(label, done, total)

    def _clear_progress(self):
        self._progress_timer.stop()
        self._pending = None

    def report(self, owner, label, done=0, total=0):
        started = owner is not self.owner
        if started:
            self.owner = owner
            self.cancel.setEnabled(True)
        if not self.cancel.isEnabled():
            return
        # Each QProgressBar.setValue can synchronously repaint the window,
        # including a pending results scroll. Coalesce only intermediate values.
        changed = self.progress.isHidden() != (total <= 0) or (total > 0 and total != self.progress.maximum())
        if not started and not changed and (not total or done < total) and self._progress_timer.isActive():
            self._pending = (label, done, total)
            return
        self._clear_progress()
        self._display(label, done, total)
        if started:
            self.show()
            announce(self.text, label)

    def _display(self, label, done, total):
        self.text.setText(label)
        self.progress.setAccessibleName(label)
        self.progress.setVisible(total > 0)
        if total > 0:
            self.progress.setRange(0, total)
            self.progress.setValue(done)
        self._progress_timer.start()

    def request_cancel(self):
        if self.owner is not None:
            self._clear_progress()
            self.cancel.setEnabled(False)
            self.text.setText(tr("Stopping…"))
            announce(self.text, tr("Stopping task"))
            from soundexplorer_services.workers import AnalysisCoordinator, Scanner
            if isinstance(self.owner, (AnalysisCoordinator, Scanner)):
                self.owner.stop_by_user()
            else:
                self.owner.cancel()

    def finish(self, owner):
        if owner is self.owner:
            self._clear_progress()
            self.owner = None
            self.hide()


class CreateTab(QPushButton):
    """Only the local List can supply indexed sources, never scan an internal drop."""
    def __init__(self, label, window):
        super().__init__(label)
        self.w = window
        self.setAcceptDrops(True)

    def accepts(self, event):
        from .creation import can_import

        source = event.source()
        return (source is not None and source in (self.w.tbl, self.w.tbl.frozen)
                and can_import(self.w, len(source.creation_keys)))

    def dragEnterEvent(self, event):
        if self.accepts(event):
            event.acceptProposedAction()
            self.setDown(True)
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self.setDown(False)

    def dropEvent(self, event):
        self.setDown(False)
        if not self.accepts(event):
            event.ignore()
            return
        from .creation import drop_variation

        keys = list(event.source().creation_keys)
        event.source().internal_drop = True
        event.acceptProposedAction()
        QTimer.singleShot(0, self, lambda: drop_variation(self.w, keys))


class SegmentSwitch(QWidget, motion.SlidingSelection):
    """One animated selection shared by an exclusive row of buttons."""

    def __init__(self, controls):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(0)
        group = QButtonGroup(self)
        for control, symbol in controls:
            control.setObjectName("viewSegment")
            control.setFlat(True)
            control.setCheckable(True)
            control.setIcon(icon(symbol, signal_checked=True))
            control.setIconSize(QSize(16, 16))
            control.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            control.setFixedHeight(max(26, self.fontMetrics().height() + 4))
            group.addButton(control)
            layout.addWidget(control, 1)
            control.installEventFilter(self)
        group.buttons()[0].setChecked(True)
        self.init_slide()
        for index, control in enumerate(group.buttons()):
            control.toggled.connect(lambda checked, i=index: self._switch(i) if checked else None)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def _marker(self):
        segment = self.slide_rect(lambda i: self.layout().itemAt(i).geometry())
        path = QPainterPath()
        path.moveTo(segment.topLeft())
        path.lineTo(segment.topRight())
        path.lineTo(segment.bottomRight() - QPoint(8, 0))
        path.lineTo(segment.bottomLeft())
        path.closeSubpath()
        return path

    def eventFilter(self, obj, event):
        if theme.signal and event.type() == QEvent.Paint:
            with QPainter(obj) as p:
                marker = self._marker().translated(-obj.x(), -obj.y())
                motion.split_label(p, obj.rect(), obj.text(), obj.icon(), obj.iconSize(), marker,
                                   enabled=obj.isEnabled(), hot=obj.underMouse())
                if obj.isDown():
                    p.fillRect(obj.rect(), motion.accent(.2))
                if obj.hasFocus() and obj.property("keyboardFocus"):
                    p.setPen(QColor(theme.SIGNAL_INK if obj.isChecked() else theme.colors.ink))
                    p.drawRect(obj.rect().adjusted(1, 1, -3, -3))
            return True
        return super().eventFilter(obj, event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(Qt.NoPen)
            segment = self.slide_rect(lambda i: self.layout().itemAt(i).geometry())
            if theme.signal:
                painter.fillPath(self._marker(), QColor(theme.highlight))
                return
            painter.setBrush(QColor(theme.colors.field))
            painter.drawRoundedRect(self.rect(), 10, 10)
            painter.setBrush(QColor(theme.selection))
            painter.drawRoundedRect(segment, 7, 7)


class ViewSwitch(SegmentSwitch):
    def __init__(self, window):
        labels = (tr("List"), tr("Space"), tr("Create"))
        window.bList = QPushButton(labels[0])
        window.bSpace = QPushButton(labels[1])
        window.bCreate = CreateTab(labels[2], window)
        controls = ((window.bList, "list"), (window.bSpace, "space"), (window.bCreate, "create"))
        super().__init__(controls)
        self.labels = labels
        for control, _ in controls:
            describe(control, tr("{0} view", control.text()))
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def update_available_space(self):
        self.fit(self.window().width())

    def fit(self, width):
        segment = max(90, max(map(self.fontMetrics().horizontalAdvance, self.labels)) + 42)
        extra = 2 * (self.update_button.sizeHint().width() + 16) if not self.update_button.isHidden() else 0
        compact = width < 3 * segment + 560 + extra
        for index, label in enumerate(self.labels):
            control = self.layout().itemAt(index).widget()
            control.setText("" if compact else label)
            control.setFixedSize(38 if compact else segment, max(26, self.fontMetrics().height() + 4))


class MenuHeading(QLabel):
    def paintEvent(self, event):
        # Child widgets are painted over the menu's scroll arrows, even beyond its frame.
        menu = self.parentWidget()
        arrow = menu.style().pixelMetric(QStyle.PM_MenuScrollerHeight, None, menu)
        top = 0 if self.property("first") else arrow
        if self.y() >= top and self.geometry().bottom() < menu.height() - arrow:
            super().paintEvent(event)
            if theme.signal:
                with QPainter(self) as p:
                    p.fillRect(self.contentsRect().left() - 9, self.contentsRect().center().y() - 4, 3, 9,
                               QColor(theme.highlight))


def menu_section(menu, title):
    """Keep the heading visible across Qt styles and outside keyboard navigation."""
    first = menu.isEmpty()
    if first:
        menu.setObjectName("contextMenu")
        menu.setSeparatorsCollapsible(False)
    # Native addSection may draw only a line. Let Qt lay out the caption as a separator.
    label = MenuHeading(title)
    label.setObjectName("menuHeading")
    label.setIndent(0)
    label.setAttribute(Qt.WA_TransparentForMouseEvents)
    label.setProperty("first", first)
    section = QWidgetAction(menu)
    section.setDefaultWidget(label)
    section.setText(title)
    section.setSeparator(True)
    section.setEnabled(False)
    menu.addAction(section)


class MenuTriggerStyle(QProxyStyle):
    """Let the button style handle geometry, focus and pointer feedback."""

    def drawItemText(self, painter, rect, flags, palette, enabled, text, role):
        background = palette.button().color()
        surface = background.name() if background.alpha() else theme.workspace_background()
        draw_ui_label(painter, rect, text, flags, palette.color(role).name(), surface)


class ShortcutMenu(QMenu):
    """Keep Qt's shortcut layout and align the visible key names to the right edge."""

    def paintEvent(self, event):
        super().paintEvent(event)
        if not theme.signal:
            return
        with QPainter(self) as p:
            p.setFont(theme.numeric_font(self))
            for action in self.actions():
                label, sep, key = action.text().partition("\t")
                if not sep or not key or action.menu():
                    continue
                rect = self.actionGeometry(action)
                if not rect.intersects(event.rect()) or not self.rect().contains(rect):
                    continue
                opt = QStyleOptionMenuItem()
                self.initStyleOption(opt, action)
                available = rect.width() - opt.fontMetrics.horizontalAdvance(label) - 60
                p.setFont(theme.numeric_font(self))
                if p.fontMetrics().horizontalAdvance(key) > available:
                    p.setFont(opt.font)
                if p.fontMetrics().horizontalAdvance(key) > available:
                    continue
                opt.rect, opt.text = rect, label
                p.fillRect(rect, QColor(theme.colors.surface))
                p.save()
                p.setFont(opt.font)
                self.style().drawControl(QStyle.CE_MenuItem, opt, p, self)
                p.restore()
                color = theme.SIGNAL_INK if opt.state & QStyle.State_Selected else theme.colors.muted
                p.setPen(QColor(color if action.isEnabled() else theme.colors.disabled))
                p.drawText(rect.adjusted(0, 0, -12, 0), Qt.AlignRight | Qt.AlignVCenter, key)


class TitleMenu(QMenu):
    """The title menus contain plain commands. Qt still lays out and selects each row."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("titleMenu")

    def paintEvent(self, event):
        # QSS makes just the native item text transparent, leaving the menu chrome intact.
        super().paintEvent(event)
        with QPainter(self) as painter:
            for action in self.actions():
                rect = self.actionGeometry(action)
                if not rect.intersects(event.rect()) or action.isSeparator():
                    continue
                option = QStyleOptionMenuItem()
                self.initStyleOption(option, action)
                selected = option.state & QStyle.State_Selected
                surface = theme.selection if selected else theme.colors.surface
                ink = theme.highlight if selected else theme.colors.ink
                if theme.signal and selected and option.state & QStyle.State_Enabled:
                    surface, ink = theme.colors.ink, theme.SIGNAL_INK
                if not option.state & QStyle.State_Enabled:
                    ink = theme.colors.disabled
                painter.setFont(option.font)
                content = rect.adjusted(theme.MENU_TEXT_INSET, 0, 0, 0)
                flags = Qt.AlignVCenter | Qt.TextSingleLine | Qt.TextShowMnemonic
                if not self.style().styleHint(QStyle.SH_UnderlineShortcut, option, self):
                    flags |= Qt.TextHideMnemonic
                draw_ui_label(painter, content, option.text, flags, ink, surface)


class TitleBar(QWidget):
    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        # Equal stretch factors alone let the wider tool group push the switch off center.
        row = self.layout()
        left = row.itemAt(0).minimumSize().width()
        right = row.itemAt(2).minimumSize().width()
        size.setWidth(size.width() + abs(left - right))
        return size


def title_bar(w):
    from .clip_panel import toggle_clips
    from .delivery import export_selection, replace_selected_reaper_items, send_selection
    from .listening import random_sound, toggle_reverse
    from .management import Maintenance, SmartCollections
    from .spotting import add_picks, show_picks

    bar = TitleBar()
    bar.setObjectName("titleBar")
    menu_style = MenuTriggerStyle(QApplication.style().objectName())
    menu_style.setParent(bar)
    row = QHBoxLayout(bar)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(4)
    layout = QHBoxLayout()
    row.addLayout(layout, 1)
    layout.setContentsMargins(theme.INSET, 0, 0, 0)
    layout.setSpacing(4)
    w.bSidebar = button("sidebar_left", tr("Show library sidebar"))
    w.bSidebar.setObjectName("sidebarToggle")
    w.bSidebar.setCheckable(True)
    w.bSidebar.setChecked(True)
    layout.addWidget(w.bSidebar)
    for title, items in (
        (
            tr("Library"),
            (
                (tr("Manage libraries…"), w._open_mgr),
                (tr("New library…"), w._quick_add_lib),
                (tr("Add folder…"), w._quick_add_folder),
                (tr("New collection…"), w._quick_add_collection),
                (tr("Smart collections…"), lambda: SmartCollections(w).exec()),
                (tr("Maintenance and usage…"), lambda: Maintenance(w).exec()),
                (tr("Clips"), lambda: toggle_clips(w)),
                (tr("Manage clips…"), lambda: show_picks(w)),
            ),
        ),
        (
            tr("Tools"),
            (
                (tr("Add clip"), lambda: add_picks(w)),
                (tr("Add clip and edit…"), lambda: add_picks(w, True)),
                (tr("Export selection…"), lambda: export_selection(w)),
                (tr("Send to REAPER…"), lambda: send_selection(w)),
                (tr("Replace selected REAPER Item…"), lambda: replace_selected_reaper_items(w)),
                (tr("Reverse playback"), lambda: toggle_reverse(w)),
                (tr("Random audition"), lambda: random_sound(w)),
                (tr("Analyzer and spectrogram…"), w._open_analyzer),
                (tr("UCS categories…"), w._open_ucs),
                (tr("Edit metadata…"), w._open_metadata_editor),
                (tr("SoundExplorer help…"), lambda: w._open_settings(page="Help")),
            ),
        ),
        (
            tr("View"),
            (
                (tr("Toggle sidebar"), lambda: w.bSidebar.toggle()),
                (tr("Toggle inspector"), lambda: w.bToggleInfo.toggle()),
                (tr("Columns…"), w._open_col_vis),
                (tr("Save layout…"), w._save_layout_dialog),
                (tr("Load layout…"), w._load_layout_dialog),
                (tr("Reset layout"), w._reset_layout),
            ),
        ),
    ):
        trigger = ActionButton(title)
        trigger.setStyle(menu_style)
        trigger.setFlat(True)
        trigger.setObjectName("menuTrigger")
        trigger.setMinimumHeight(28)
        menu = TitleMenu(trigger)
        for text, callback in items:
            menu.addAction(text, callback)
        bind_menu(trigger, menu)
        layout.addWidget(trigger)
    w.bCreateUndo = button("undo", tr("Undo"), 28)
    w.bCreateRedo = button("redo", tr("Redo"), 28)
    for control in (w.bCreateUndo, w.bCreateRedo):
        control.hide()
        control.setFocusPolicy(Qt.NoFocus)
        layout.addWidget(control)
    layout.addStretch()
    w.viewSwitch = ViewSwitch(w)
    # Center against the visible title area, including the gap above the panels.
    row.addWidget(w.viewSwitch, 0, Qt.AlignBottom)
    layout = QHBoxLayout()
    row.addLayout(layout, 1)
    layout.setSpacing(4)
    layout.addStretch()
    from .update_check import UpdateCapsule
    w.updateCapsule = UpdateCapsule(w)
    w.viewSwitch.update_button = w.updateCapsule
    layout.addWidget(w.updateCapsule)
    layout.addWidget(w.updateCapsule.gap)
    w.updateCapsule.session.changed.connect(w.viewSwitch.update_available_space)
    w.bSaveLayout = button("layout", tr("Workspace layouts (F1–F9)"))
    w.bSettings = button("settings", tr("Settings and help"))
    w.bToggleInfo = button("sidebar_right", tr("Show file inspector"))
    w.bToggleInfo.setCheckable(True)
    w.bToggleInfo.setChecked(w._settings.get("show_info_panel", True))
    layout.addWidget(w.bToggleInfo)
    layout.addWidget(w.bSaveLayout)
    layout.addWidget(w.bSettings)
    if w.custom_frame:
        layout.addSpacing(4)
        w.maximize = button("maximize", tr("Maximize"))
        close = button("x_mark", tr("Close"))
        close.setObjectName("closeWindow")
        for control, callback in (
            (button("minimize", tr("Minimize")), w.showMinimized),
            (w.maximize, w.toggle_maximized),
            (close, w.close),
        ):
            control.setFixedSize(42, 32)
            control.setIconSize(QSize(15, 15))
            control.clicked.connect(callback)
            layout.addWidget(control)
    return bar


class WorkspaceWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.custom_frame = sys.platform == "win32" and QApplication.platformName() == "windows"
        if self.custom_frame:
            self.setWindowFlag(Qt.FramelessWindowHint)

    def resize_default(self):
        area = self.screen().availableGeometry()
        self.resize(min(1500, area.width()), min(850, area.height()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "viewSwitch"):
            self.viewSwitch.fit(self.width())
        if hasattr(self, "infoPanel"):
            adapt_workspace(self)

    def showEvent(self, event):
        super().showEvent(event)
        if hasattr(self, "infoPanel"):
            adapt_workspace(self)
        if self.custom_frame:
            # Restore the resizable style used by Windows Snap on frameless windows.
            from ctypes import windll, wintypes

            user32 = windll.user32
            hwnd = wintypes.HWND(int(self.winId()))
            style = user32.GetWindowLongW(hwnd, -16)
            if not style & 0x40000:  # WS_THICKFRAME
                user32.SetWindowLongW(hwnd, -16, style | 0x40000)

    def toggle_maximized(self):
        self.showNormal() if self.isMaximized() else self.showMaximized()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and hasattr(self, "maximize"):
            command = "restore" if self.isMaximized() else "maximize"
            describe(self.maximize, tr(command.title())).setIcon(icon(command))

    def nativeEvent(self, kind, message):
        if self.custom_frame and kind == b"windows_generic_MSG" and hasattr(self, "titleBar"):
            hit = frame_hit(self, message)
            if hit is not None:
                return True, hit
        return super().nativeEvent(kind, message)

    def keyPressEvent(self, event):
        # Space belongs to playback in the workspace. Return activates the focused action.
        focus = self.focusWidget()
        if event.key() == Qt.Key_Escape and not event.modifiers() and self.wav.cancel_selection():
            event.accept()
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not event.modifiers():
            if isinstance(focus, QPushButton) and focus.window() is self:
                if not event.isAutoRepeat():
                    focus.click()
                event.accept()
                return
        if event.key() == Qt.Key_Alt:
            event.accept()
            return
        super().keyPressEvent(event)

    def statusBar(self):
        return self.feedback

    def refresh_transport(self):
        width = self.transport.width()
        gap = 2 if width < 540 else 4
        self.searchTools.setSpacing(gap)
        size = 26 if width < 540 else 32
        for tool in (self.bRandom, self.bFilters, self.personalFilters.button, self.bOnlyMarked, self.bAnalyzer):
            tool.setFixedSize(size, 32)
        label = tr("Scope") if width >= 920 else ""
        self.bScope.setText(label)
        self.bScope.setFixedWidth(self.bScope.fontMetrics().horizontalAdvance(label) + 42 if label else size)
        self.inp.setPlaceholderText(shortcut_hint(self, tr("Search files"), "search") if width >= 540 else tr("Search files"))
        compact = width < 800
        self.waveTools.setSpacing(1 if compact else 4)
        self.bFullFile.setText("" if compact else tr("Full file"))
        self.bFullFile.setFlat(compact)
        self.bFullFile.setFixedWidth(28 if compact else self.bFullFile.sizeHint().width())
        for control, title, symbol in (
            (self.bUndoClip, tr("Undo"), "undo"),
            (self.bUpdateClip, tr("Update Clip"), "tick"),
        ):
            if control.isFlat() != compact:
                control.setFlat(compact)
                control.setIcon(icon(symbol) if compact else QIcon())
                control.setText("" if compact else title)
            if compact:
                control.setFixedSize(26, 28)
            else:
                control.setFixedSize(control.sizeHint())
        for label, example in ((self.spdLabel, "399.99%"), (self.pitchLabel, "-79.77 st")):
            preferred = label.fontMetrics().horizontalAdvance(example) + 14
            label.setFixedWidth(min(preferred, max(60, (width - 238) // 2)))
        self.bResetTransport.setFixedWidth(26 if compact else 32)
        if hasattr(self, "takes"):
            self.takes.refresh_label()
        self.fit_wave_tools()
        self.transport.layout().setSpacing(2 if width < 500 else 4)
        icon_only = (self.bPlay, self.bStop, self.bLoop, self.bReverse, self.bMatch)
        space = width - self.bVolume.width() - self.volSld.minimumWidth() - 12
        gap = self.transport.layout().spacing()
        space -= sum(button.width() + gap for button in self.reference_buttons.values())
        compact_width = min(36, max(26, space // len(icon_only) - gap))
        for control in icon_only:
            control.set_compact(True, compact_width)
        self.volSld.setMaximumWidth(100 if width >= 600 else 66)

    def fit_wave_tools(self):
        # Count hidden controls too so resizing back across the threshold is stable.
        width = self.transport.width()
        gap = self.waveTools.spacing()
        required = self.waveTools.minimumSize().width()
        loop_width = self.bLoopMaker.sizeHint().width() + gap
        if self.bLoopMaker.isHidden():
            required += loop_width
        if self.spdLabel.isHidden():
            required += self.spdLabel.width() + gap
        # If the extra button alone would displace Loop Maker, keep the
        # Full file command in the adjacent Take menu at this width.
        full_width = self.bFullFile.width() + gap
        if self.bFullFile.isHidden():
            required += full_width
        menu_only = width < 700 and width < required
        self.bFullFile.setVisible(not menu_only)
        if menu_only:
            required -= full_width
        self.bLoopMaker.setVisible(width >= required)
        self.spdLabel.setVisible(width >= required - loop_width)

    def eventFilter(self, obj, event):
        if obj is getattr(self, "spdSld", None) and event.type() == QEvent.Wheel:
            from .listening import semitone_wheel
            semitone_wheel(self, event)
            return True
        if obj is getattr(self, "transport", None) and event.type() in (QEvent.Resize, QEvent.Show):
            self.refresh_transport()
        if event.type() == QEvent.LayoutRequest and obj is self.waveTools.parentWidget():
            self.fit_wave_tools()
        if event.type() == QEvent.ShortcutOverride and event.key() in (Qt.Key_Left, Qt.Key_Right):
            # Give navigation and value controls precedence over Region shortcuts.
            event.accept()
            return True
        if event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter) and not event.modifiers():
            if obj is self.folderTree and obj.currentItem():
                self._sb_folder(obj.currentItem(), 0)
                return True
            if obj is self.histList and obj.currentItem():
                self._on_hist_clicked(obj.currentItem())
                return True
        return super().eventFilter(obj, event)


def frame_hit(w, message):
    """Delegate drag, double click and edge sizing to Windows, in client coordinates."""
    from ctypes import byref, c_short, windll, wintypes

    msg = wintypes.MSG.from_address(int(message))
    # Ignore only a bare Alt release (WM_SYSCOMMAND / SC_KEYMENU).
    if msg.message == 0x112 and (msg.wParam & 0xFFF0) == 0xF100 and msg.lParam == 0:
        return 0
    if msg.message != 0x84:  # WM_NCHITTEST
        return None
    point = wintypes.POINT(c_short(msg.lParam).value, c_short(msg.lParam >> 16).value)
    windll.user32.ScreenToClient(wintypes.HWND(msg.hWnd), byref(point))
    x, y = round(point.x / w.devicePixelRatioF()), round(point.y / w.devicePixelRatioF())
    if not w.isMaximized():
        # HTLEFT through HTBOTTOMRIGHT
        horizontal = 0 if x < 5 else 2 if x >= w.width() - 5 else 1
        vertical = 0 if y < 5 else 2 if y >= w.height() - 5 else 1
        edge = ((13, 12, 14), (10, 0, 11), (16, 15, 17))[vertical][horizontal]
        if edge:
            return edge
    if w.titleBar.geometry().contains(x, y) and not isinstance(w.childAt(x, y), QPushButton):
        return 2  # HTCAPTION
    return None
