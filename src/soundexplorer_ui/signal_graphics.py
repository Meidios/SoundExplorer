"""Static SIGNAL marks and the short scan used by existing operation feedback."""

from PySide6.QtCore import QLine, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter

from . import theme


def number_chip(p, bounds, text, *, active=False, inverted=False, center=False):
    """Place the identifier inside existing content bounds. Never extend the hit area."""
    p.save()
    font = QFont(p.font())
    font.setFamilies([theme.SIGNAL_GRID_FONT, "Inter"])
    font.setWeight(QFont.Normal)
    size = min(max(12, font.pixelSize()), 17, bounds.height() - 3)
    while size >= 9:
        font.setPixelSize(size)
        p.setFont(font)
        fm = p.fontMetrics()
        width = fm.horizontalAdvance(text) + 10
        if width <= bounds.width() and fm.height() <= bounds.height():
            break
        size -= 1
    else:
        p.restore()
        return 0
    chip = QRect(bounds.left(), 0, width, min(bounds.height(), fm.height() + 4))
    chip.moveCenter(bounds.center())
    if not center:
        chip.moveLeft(bounds.left())
    fill = theme.highlight if active else theme.colors.muted
    p.fillRect(chip, QColor(theme.SIGNAL_INK if inverted else fill))
    p.setPen(QColor(theme.highlight if inverted else theme.SIGNAL_INK))
    p.drawText(chip, Qt.AlignCenter, text)
    p.restore()
    return width


def standby(p, bounds, *, caption=True):
    """Keep the center clear for the host's translated empty-state message."""
    if bounds.width() < 155 or bounds.height() < 168:
        return
    p.save()
    p.setClipRect(bounds, Qt.IntersectClip)
    p.setRenderHint(QPainter.Antialiasing, False)
    x, y = bounds.center().x(), bounds.center().y()
    size = min(132, bounds.width() - 80, bounds.height() // 2 - 50 if caption else bounds.height() - 94)
    top = y - size - 34 if caption else y - size // 2 - 12
    # Sparse registration marks, never drawn beneath the message or the emblem.
    step = 48
    marks = []
    for dy in range(step, bounds.height() // 2 - 14, step):
        for cy in (y - dy, y + dy):
            for dx in range(step, bounds.width() // 2 - 14, step):
                if dx < max(76, size // 2 + 26) and (dy == step or top - 20 <= cy <= top + size + 20):
                    continue
                for cx in (x - dx, x + dx):
                    marks.extend((QLine(cx - 2, cy, cx + 2, cy), QLine(cx, cy - 2, cx, cy + 2)))
    p.setPen(QColor(theme.SIGNAL_ROW_LINE))
    if marks:
        p.drawLines(marks)
    if size >= 54:
        left = x - size // 2
        theme.signal_emblem().render(p, QRectF(left, top, size, size))
        p.setPen(QColor(theme.colors.control))
        for cx in (left - 4, left + size + 4):
            for cy in (top - 4, top + size + 4):
                p.drawLine(cx - 3, cy, cx + 3, cy)
                p.drawLine(cx, cy - 3, cx, cy + 3)
        line = y + 36 if caption else top + size + 20
        face = QFont(theme.SIGNAL_DATA_FONT)
        face.setPixelSize(12)
        p.setFont(face)
        p.drawText(QRect(x - 54, line, 70, 16), Qt.AlignVCenter | Qt.AlignLeft, "S/E 04")
        theme.paint_stripes(p, x + 54, line + 3, 10, theme.highlight)
    p.restore()


def scan(p, bounds, progress):
    """A narrow dotted edge. The existing transition supplies both timing and invalidation."""
    if not 0 < progress < 1 or bounds.isEmpty():
        return
    p.save()
    p.setClipRect(bounds, Qt.IntersectClip)
    x = bounds.left() + round((bounds.width() + 12) * progress)
    color = QColor(theme.highlight)
    for column, alpha in enumerate((185, 85, 35)):
        color.setAlpha(alpha)
        for y in range(bounds.top(), bounds.bottom(), 5):
            p.fillRect(x - 5 * column, y, 2, 2, color)
    p.restore()
