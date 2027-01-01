"""Interruptible visual feedback. Playback and keyboard commands never wait for an animation."""

import sys
from ctypes import byref, c_int

from PySide6.QtCore import QEasingCurve, QEvent, QPropertyAnimation, QRectF, QSignalBlocker, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath
from PySide6.QtWidgets import QApplication, QGraphicsOpacityEffect, QPushButton, QStyle, QWidget

from . import theme

HOVER_MS = 110
MENU_MS = 120
PANEL_MS = 160
EDIT_MS = 150
CONFIRM_MS = 180
MAP_MS = 200


def system_reduces_motion():
    style = QApplication.styleHints()
    hints = style.accessibility()
    if hints.contrastPreference() == Qt.ContrastPreference.HighContrast:
        return True
    if sys.platform == "win32":
        from ctypes import windll

        enabled = c_int()
        # SPI_GETCLIENTAREAANIMATION is read-only. Check again on the next interaction.
        if windll.user32.SystemParametersInfoW(0x1042, 0, byref(enabled), 0):
            return not enabled.value
    return False


def reduced(widget):
    window = widget.window()
    while not isinstance(settings := getattr(window, "_settings", None), dict):
        if not window.parentWidget():
            settings = {}
            break
        window = window.parentWidget().window()
    return (
        settings.get("reduce_motion", not settings.get("show_glow_effect", True))
        or settings.get("theme") == "contrast"
        or system_reduces_motion()
    )


class Tween(QVariantAnimation):
    """One interruptible scalar per visual property. Never defer application state."""

    def __init__(self, owner, change=None, *, initial=0., done=None):
        super().__init__(owner)
        self.level = initial
        self.change = change
        self.done = done
        self.valueChanged.connect(self._apply)
        if done:
            self.finished.connect(done)

    @property
    def running(self):
        return self.state() == QVariantAnimation.Running

    def _apply(self, value):
        self.level = value
        if self.change:
            self.change(value)
        else:
            self.parent().update()

    def snap(self, value=0.):
        self.stop()
        self._apply(float(value))

    def to(self, end, ms=HOVER_MS, *, start=None, curve=QEasingCurve.OutCubic):
        self.stop()
        begin = self.level if start is None else start
        if begin == end or not self.parent().isVisible() or reduced(self.parent()):
            self.snap(end)
            if self.done:
                self.done()
            return
        with QSignalBlocker(self):
            self.setDuration(ms)
            self.setEasingCurve(curve)
            self.setStartValue(float(begin))
            self.setEndValue(float(end))
            self.setCurrentTime(0)
        self._apply(float(begin))
        self.start()


def accent(alpha):
    return QColor(*theme.ACCENT_RGB, round(255 * alpha))


def _ancestor_effect(widget):
    parent = widget.parentWidget()
    while parent:
        if parent.graphicsEffect():
            return True
        parent = parent.parentWidget()
    return False


def disclosure(button, body, opened, *, animate=True, size=False):
    """Couple chevron and content opacity. The sidebar owns its splitter sizes."""
    from .icons import icon

    def move(amount):
        button.setIcon(icon("expand", angle=round(90 * amount)))
        if size:
            body.setMaximumHeight(round(body.sizeHint().height() * amount))
        if body.graphicsEffect():
            body.graphicsEffect().setOpacity(max(0., (amount - .35) / .65))

    def settle():
        expanded = bool(button._fold.level)
        button.setIcon(icon("collapse" if expanded else "expand"))
        body.setGraphicsEffect(None)
        if size:
            body.setVisible(expanded)
            body.setMaximumHeight(16777215)

    if not hasattr(button, "_fold"):
        button._fold = Tween(button, move, initial=float(body.isVisible()), done=settle)
    tween = button._fold
    if not animate or reduced(button) or not button.isVisible() or tween.level == opened:
        tween.stop()
        tween.level = float(opened)
        settle()
        return
    if size:
        body.show()
    if not _ancestor_effect(body) and not body.graphicsEffect():
        body.setGraphicsEffect(QGraphicsOpacityEffect(body))
    tween.to(opened, PANEL_MS)


class _Departure(QWidget):
    """Briefly retain the old pixels without retaining input or layout space."""

    def __init__(self, source):
        super().__init__(source.parentWidget())
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setGeometry(source.geometry())
        self.image = source.grab()
        self.fade = Tween(self, done=self.dismiss)
        self.show()
        self.raise_()
        self.fade.to(0, MENU_MS, start=1.)

    def dismiss(self):
        self.fade.stop()
        self.hide()
        self.deleteLater()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setOpacity(self.fade.level)
            painter.drawPixmap(0, 0, self.image)


def clear_departure(widget):
    parent = widget.parentWidget()
    if parent:
        for old in parent.findChildren(_Departure, options=Qt.FindDirectChildrenOnly):
            old.dismiss()


def depart(widget):
    clear_departure(widget)
    if widget.parentWidget() and widget.isVisible() and not reduced(widget):
        _Departure(widget)


class _Emphasis(QWidget):
    def __init__(self, owner):
        super().__init__(owner)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.fade = Tween(self, done=self.hide)
        owner.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Resize and not self.isHidden():
            self.setGeometry(obj.rect())
        elif event.type() == QEvent.Hide:
            self.fade.stop()
            self.hide()
        return False

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(accent(.24 * self.fade.level))
            p.drawRoundedRect(self.rect(), theme.RADIUS, theme.RADIUS)


def emphasize(widget, ms=CONFIRM_MS):
    if not widget.isVisible() or reduced(widget):
        return
    if not hasattr(widget, "_emphasis"):
        widget._emphasis = _Emphasis(widget)
    overlay = widget._emphasis
    overlay.setGeometry(widget.rect())
    overlay.show()
    overlay.raise_()
    overlay.fade.to(0, ms, start=1, curve=QEasingCurve.InOutQuad)


def split_label(p, rect, text, icon, size, marker, *, enabled=True, hot=False):
    """Paint the foreground on each side of the moving accent edge."""
    fm = p.fontMetrics()
    gap = 4 if text and not icon.isNull() else 0
    width = 0 if icon.isNull() else size.width()
    label = fm.elidedText(text, Qt.ElideRight, max(0, rect.width() - width - gap))
    x = rect.x() + (rect.width() - width - gap - fm.horizontalAdvance(label)) // 2
    bounds = QPainterPath()
    bounds.addRect(QRectF(rect))
    for on, clip in ((False, bounds.subtracted(marker)), (True, bounds.intersected(marker))):
        if clip.isEmpty():
            continue
        p.save()
        p.setClipPath(clip, Qt.IntersectClip)
        color = theme.SIGNAL_INK if on else theme.colors.ink if hot else theme.colors.muted
        p.setPen(QColor(color if enabled else theme.colors.disabled))
        if width:
            icon.paint(p, x, rect.y() + (rect.height() - size.height()) // 2, width, size.height(),
                       Qt.AlignCenter, QIcon.Normal if enabled else QIcon.Disabled, QIcon.On if on else QIcon.Off)
        p.drawText(x + width + gap, rect.y(), rect.width(), rect.height(), Qt.AlignLeft | Qt.AlignVCenter, label)
        p.restore()


class SlidingSelection:
    """Animated tab position in logical indices, independent of changing tab widths."""

    def init_slide(self):
        self._progress = 0.0
        self._slide = Tween(self, self._move)

    def _switch(self, index):
        self._slide.to(index, PANEL_MS, start=self._progress)

    def _move(self, value):
        self._progress = value
        self.update()
        if theme.signal and self.layout():
            for i in range(self.layout().count()):
                self.layout().itemAt(i).widget().update()

    def slide_rect(self, rect_at):
        left = int(self._progress)
        fraction = self._progress - left
        rect = rect_at(left)
        if fraction:
            other = rect_at(left + 1)
            rect.moveLeft(rect.left() + round((other.left() - rect.left()) * fraction))
            rect.setWidth(rect.width() + round((other.width() - rect.width()) * fraction))
        return rect


class ToggleIndicatorButton(QPushButton):
    """The short underline keeps the active state legible without color."""

    highlight_checked = True

    def initStyleOption(self, option):
        super().initStyleOption(option)
        if not self.highlight_checked:
            option.state &= ~QStyle.State_On
            option.state |= QStyle.State_Off

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.highlight_checked and self.isChecked():
            with QPainter(self) as painter:
                painter.fillRect((self.width() - 12) // 2, self.height() - 4, 12, 2, QColor(theme.colors.ink))


class ActionButton(ToggleIndicatorButton):
    """Keep the native hit target, focus ring and click timing."""

    pointer_activation = False
    _hover = None
    _level = 0.0

    def __init__(self, *args):
        super().__init__(*args)
        self.setProperty("pointerHover", True)
        self.clicked.connect(self._confirm)

    def _confirm(self):
        if self.pointer_activation and self.objectName() != "closeWindow":
            emphasize(self, 80)

    def mouseReleaseEvent(self, event):
        self.pointer_activation = event.button() == Qt.LeftButton
        try:
            super().mouseReleaseEvent(event)
        finally:
            self.pointer_activation = False

    def _target(self, level):
        if self._hover:
            self._hover.stop()
        if reduced(self) or not self.isEnabled() or not self.isVisible():
            self._set_level(level)
            return
        if not self._hover:
            self._hover = QVariantAnimation(self)
            self._hover.setDuration(HOVER_MS)
            self._hover.setEasingCurve(QEasingCurve.OutCubic)
            self._hover.valueChanged.connect(self._set_level)
        self._hover.setStartValue(self._level)
        self._hover.setEndValue(level)
        self._hover.start()

    def _set_level(self, value):
        self._level = value
        self.update()

    def enterEvent(self, event):
        super().enterEvent(event)
        self._target(1.0)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._target(0.0)

    def hideEvent(self, event):
        if self._hover:
            self._hover.stop()
        self._level = 0.0
        super().hideEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._level and self.isEnabled() and not self.isDown() and self.objectName() != "closeWindow":
            color = QColor(theme.colors.ink)
            color.setAlphaF(0.085 * self._level)
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.Antialiasing)
                painter.setPen(Qt.NoPen)
                painter.setBrush(color)
                radius = max(0, theme.RADIUS - 1)
                painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), radius, radius)


class _PanelReveal(QGraphicsOpacityEffect):
    def __init__(self, panel, direction):
        super().__init__(panel)
        self.direction = direction

    def draw(self, painter):
        painter.save()
        bounds = self.sourceBoundingRect()
        painter.setClipRect(bounds, Qt.IntersectClip)
        painter.translate(round(self.direction * bounds.width() * (1 - self.opacity())), 0)
        super().draw(painter)
        painter.restore()


class _PanelSlide(QWidget):
    """Slide the live panel in and its last frame out. Resize the splitter only once."""

    def __init__(self, trigger, panel):
        super().__init__(trigger.window().centralWidget())
        self.hide()
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.panel = panel
        self.direction = -1 if panel is trigger.window().sidebar else 1
        self.progress = Tween(trigger, self.advance, initial=float(panel.isVisible()), done=self.finish)
        self.image = None

    def toggle(self, opened, animate):
        panel = self.panel
        start = self.progress.level if self.progress.running else float(panel.isVisible())
        self.progress.stop()
        self.finish()
        if not animate or start == opened or reduced(panel) or not panel.window().isVisible():
            panel.setVisible(opened)
            return
        if opened:
            panel.show()
            if _ancestor_effect(panel) or panel.findChild(QGraphicsOpacityEffect):
                return
            panel.setGraphicsEffect(_PanelReveal(panel, self.direction))
        else:
            bounds = panel.rect()
            bounds.moveTopLeft(panel.mapTo(self.parentWidget(), bounds.topLeft()))
            self.setGeometry(bounds)
            self.image = panel.grab()
            panel.hide()
            self.show()
            self.raise_()
        self.progress.to(float(opened), 210, start=start)

    def advance(self, level):
        if self.image is not None:
            self.update()
        elif isinstance(effect := self.panel.graphicsEffect(), _PanelReveal):
            effect.setOpacity(level)

    def finish(self):
        self.hide()
        self.image = None
        if isinstance(self.panel.graphicsEffect(), _PanelReveal):
            self.panel.setGraphicsEffect(None)

    def paintEvent(self, event):
        if self.image is not None and self.panel.parentWidget().isVisible():
            with QPainter(self) as painter:
                level = self.progress.level
                x = round(self.direction * self.width() * (1 - level))
                painter.fillRect(self.rect().translated(x, 0), QColor(theme.colors.background))
                painter.setOpacity(level)
                painter.drawPixmap(x, 0, self.image)


def panel_transition(trigger, panel, opened):
    if not hasattr(trigger, "_panel_slide"):
        trigger._panel_slide = _PanelSlide(trigger, panel)
    trigger._panel_slide.toggle(opened, trigger.pointer_activation)


def reveal_page(panel, animate=True):
    """Apply final geometry immediately and release the temporary layer on completion."""
    if panel.graphicsEffect():
        panel.setGraphicsEffect(None)
    if not animate or not panel.window().isVisible() or reduced(panel):
        return
    # Qt cannot composite nested widget effects reliably when a section is
    # still collapsing or the whole inspector has just been opened.
    if _ancestor_effect(panel) or panel.findChild(QGraphicsOpacityEffect):
        return
    effect = QGraphicsOpacityEffect(panel)
    panel.setGraphicsEffect(effect)
    animation = QPropertyAnimation(effect, b"opacity", effect)
    animation.setDuration(PANEL_MS)
    animation.setEasingCurve(QEasingCurve.OutCubic)
    animation.setStartValue(0.62)
    animation.setEndValue(1.0)
    animation.finished.connect(lambda: panel.setGraphicsEffect(None))
    animation.start()


def bind_menu(trigger, menu):
    animation = QPropertyAnimation(menu, b"windowOpacity", menu)
    animation.setDuration(MENU_MS)
    animation.setEasingCurve(QEasingCurve.OutCubic)
    animation.setStartValue(0.72)
    animation.setEndValue(1.0)

    def reset():
        animation.stop()
        menu.setWindowOpacity(1.0)

    def open_menu():
        animate = trigger.pointer_activation and not reduced(trigger)
        if animate:
            animation.start()
        menu.popup(trigger.mapToGlobal(trigger.rect().bottomLeft()))
        if not trigger.pointer_activation:
            menu.setActiveAction(next((a for a in menu.actions() if a.isEnabled()), None))

    menu.aboutToHide.connect(reset)
    trigger.clicked.connect(open_menu)
