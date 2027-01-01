"""The appearance draft is independent of the live application palette."""

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import QWidget

from . import theme
from .i18n import tr
from .icons import renderer


class SignalPreview(QWidget):
    # A fixed example keeps the waveform comparable across colors, without loading user audio.
    ENVELOPE = (1, 2, 2, 7, 13, 8, 14, 10, 7, 9, 6, 4, 5, 4, 3, 2, 2, 3, 2, 7, 12, 9, 10, 6, 8, 5, 4, 5, 3, 2, 3, 2,
                1, 2, 1, 1, 1, 4, 8, 6, 5, 6, 3, 4, 2, 3, 2, 2, 1, 1, 1, 1)

    def __init__(self):
        super().__init__()
        self.setFixedHeight(116)
        self.setAccessibleName(tr("SIGNAL color preview"))
        self.set_accent(theme.SIGNAL_ACCENT)

    def set_accent(self, value):
        self.draft = theme.signal_palette(value)
        self.source = QColor(value).name() if isinstance(value, str) and QColor.isValidColorName(value) else theme.SIGNAL_ACCENT
        self.ratio = theme.contrast(theme.SIGNAL_INK, self.draft.accent)
        description = tr("Preset {0} · Displayed {1} · Text contrast {2:.1f}:1",
                         self.source.upper(), self.draft.accent.upper(), self.ratio)
        self.setAccessibleDescription(description)
        self.setToolTip(description)
        self.update()

    def paintEvent(self, event):
        c = theme.PALETTES["signal"]
        accent, ink = QColor(self.draft.accent), QColor(theme.SIGNAL_INK)
        with QPainter(self) as p:
            p.fillRect(self.rect(), QColor(c.surface))
            font = QFont(self.font())
            font.setPixelSize(min(15, max(12, font.pixelSize())))
            p.setFont(font)
            width = self.width() - 20
            fields = (
                (QColor(self.source), tr("Preset"), self.source.upper(), round(width * .32)),
                (accent, tr("Displayed"), self.draft.accent.upper(), round(width * .35)),
                (None, tr("Text contrast"), f"{self.ratio:.1f}:1", round(width * .33)),
            )
            stacked = any(p.fontMetrics().horizontalAdvance(f"{label}  {value}") + (26 if color else 0) > span
                          for color, label, value, span in fields)
            if stacked:
                compact = QFont(font)
                compact.setPixelSize(12)
                p.setFont(compact)
            x = 10
            for color, label, value, span in fields:
                box = QRect(x, 0, span, 36)
                if color:
                    p.fillRect(x, 11, 14, 14, color)
                    box.adjust(20, 0, -6, 0)
                align = Qt.AlignVCenter | (Qt.AlignLeft if color else Qt.AlignRight)
                if stacked:
                    p.setPen(QColor(c.muted))
                    p.drawText(box.adjusted(0, 1, 0, -18), align, label)
                    box.adjust(0, 16, 0, -1)
                p.setPen(QColor(c.ink))
                p.drawText(box, align, value if stacked else f"{label}  {value}")
                x += span

            row = QRect(10, 36, self.width() - 20, 30)
            p.fillRect(row, accent)
            p.setPen(ink)
            font.setWeight(QFont.DemiBold)
            p.setFont(font)
            name = p.fontMetrics().elidedText("METL_Steel_Hit_04.wav", Qt.ElideMiddle, max(0, row.width() - 46))
            p.drawText(row.adjusted(8, 0, -32, 0), Qt.AlignVCenter | Qt.AlignLeft, name)
            theme.paint_stripes(p, row.right(), row.top(), row.height(), ink)
            p.fillRect(10, 74, 32, 32, accent)
            renderer("play", theme.SIGNAL_INK).render(p, QRectF(17, 81, 18, 18))
            wave = QRect(50, 74, self.width() - 60, 32)
            p.fillRect(wave, ink)
            start, end = wave.x() + wave.width() // 4, wave.x() + wave.width() * 2 // 3
            p.fillRect(start, wave.y(), end - start, wave.height(), QColor(self.draft.region))
            neutral = QColor(theme.SIGNAL_SAMPLES)
            for i in range(0, wave.width(), 3):
                x = wave.x() + i
                h = self.ENVELOPE[i * len(self.ENVELOPE) // wave.width()]
                p.fillRect(x, 90 - h, 2, 2 * h, accent if start <= x < end else neutral)
            for edge in (start, end):
                p.fillRect(edge, wave.y(), 2, wave.height(), accent)
            cursor = wave.center().x()
            p.fillRect(cursor - 1, wave.y(), 4, wave.height(), ink)
            p.fillRect(cursor, wave.y(), 2, wave.height(), QColor(theme.SIGNAL_CURSOR))
