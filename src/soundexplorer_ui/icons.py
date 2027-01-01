"""SoundExplorer SVG symbols. Paths use a 24-unit grid and round joins."""

from functools import lru_cache

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QIcon, QIconEngine, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from . import theme
from .ucs_symbols import SYMBOLS

HISTORY_ICONS = ("undo", "redo")

PATHS = {
    "create": "M3 4H15V8H3ZM9 10H21V14H9ZM3 16H17V20H3Z",
    "space": "M5 7a1 1 0 1 0 2 0a1 1 0 1 0 -2 0 M12 4a1 1 0 1 0 2 0a1 1 0 1 0 -2 0 M17 11a1.6 1.6 0 1 0 3.2 0a1.6 1.6 0 1 0 -3.2 0 M9 12a1.5 1.5 0 1 0 3 0a1.5 1.5 0 1 0 -3 0 M4 17a1 1 0 1 0 2 0a1 1 0 1 0 -2 0 M13 19a1 1 0 1 0 2 0a1 1 0 1 0 -2 0",
    "fit_space": "M4 9V4H9M15 4H20V9M20 15V20H15M9 20H4V15",
    "minus": "M5 12H19",
    "book": "M12 6Q7 3 2 5V20Q7 18 12 21Q17 18 22 20V5Q17 3 12 6V21",
    "feedback": "M5 3H19Q22 3 22 6V14Q22 17 19 17H10L4 21V17Q2 17 2 14V6Q2 3 5 3ZM7 8H17M7 12H13",
    "info": "M22 12A10 10 0 1 1 2 12A10 10 0 1 1 22 12M12 11V17M12 7V7.2",
    "clips": "M3 15V5Q3 3 5 3H17M9 7H20Q22 7 22 9V19Q22 21 20 21H9Q7 21 7 19V9Q7 7 9 7ZM11 13V15M14.5 10.5V17.5M18 12V16",
    "globe": "M22 12A10 10 0 1 1 2 12A10 10 0 1 1 22 12M2 12H22M12 2C6 7 6 17 12 22C18 17 18 7 12 2",
    "reset": "M3 4V10H9M3 10A9 9 0 1 1 5 18",
    # Lucide 0.468.0, shared with FrameNote and ZipMerge. See LICENSE-lucide.txt.
    "undo": "M9 14 4 9l5-5 M4 9h10.5a5.5 5.5 0 0 1 5.5 5.5a5.5 5.5 0 0 1-5.5 5.5H11",
    "redo": "m15 14 5-5-5-5 M20 9H9.5A5.5 5.5 0 0 0 4 14.5A5.5 5.5 0 0 0 9.5 20H13",
    "issues": "M22 12A10 10 0 1 1 2 12A10 10 0 1 1 22 12M14 12A2 2 0 1 1 10 12A2 2 0 1 1 14 12",
    "grip": "M9 5h.4m5.6 0h.4M9 12h.4m5.6 0h.4M9 19h.4m5.6 0h.4",
    "reverse": "M19 5v14L7 12zM4 5v14",
    "listen": "M3 16v-4a9 9 0 0 1 18 0v4M3 13h4v7H5a2 2 0 0 1-2-2zM21 13h-4v7h2a2 2 0 0 0 2-2z",
    "dice": "M6 3H18Q21 3 21 6V18Q21 21 18 21H6Q3 21 3 18V6Q3 3 6 3Z"
            "M7.5 7.25v.5m9-.5v.5M12 11.75v.5M7.5 16.25v.5m9-.5v.5",
    "match": "M3 6h18M3 18h18M4 11v2m4-4v6m4-5v4m4-5v6m4-4v2",
    "compare": "M2 8h17l-4-4m7 12H5l4 4",
    "star": "M12 2.3l3 6.3 7 .9-5.1 4.9 1.3 7-6.2-3.4-6.2 3.4 1.3-7L2 9.5l7-.9Z",
    "swatch": "M6 4h12q2 0 2 2v12q0 2-2 2H6q-2 0-2-2V6q0-2 2-2Z",
    "play": "M5.5 5Q5.5 3 7.4 4L19.3 10.8Q21.2 12 19.3 13.2L7.4 20Q5.5 21 5.5 19Z",
    "pause": "M5.5 5Q5.5 4.5 6 4.5H9V19.5H6Q5.5 19.5 5.5 19ZM15 4.5H18Q18.5 4.5 18.5 5V19Q18.5 19.5 18 19.5H15Z",
    "stop": "M7 4.5H17Q19.5 4.5 19.5 7V17Q19.5 19.5 17 19.5H7Q4.5 19.5 4.5 17V7Q4.5 4.5 7 4.5Z",
    "loop": "M3 13V10.5A5 5 0 0 1 8 5.5H19L15.5 2M19 5.5L15.5 9M21 11V13.5A5 5 0 0 1 16 18.5H5L8.5 22M5 18.5L8.5 15",
    "take": "M3 4V20M21 4V20M7 10V14M10.5 6V18M14 9V15M17 11V13",
    "fade_linear": "M2 20L22 4M2 4L22 20",
    "fade_power": "M2 20C8.7 11.6 15.3 4 22 4M2 4C8.7 4 15.3 11.6 22 20",
    "fade_s": "M2 20C8.7 20 15.3 4 22 4M2 4C8.7 4 15.3 20 22 20",
    "send": "M3 10L21 3L14 21L10 14ZM10 14L21 3",
    "folder": "M2 6Q2 4 4 4H9L12 7H20Q22 7 22 9V18Q22 20 20 20H4Q2 20 2 18Z",
    "folder_open": "M2 18V6Q2 4 4 4H9L12 7H19Q21 7 21 9M2 19 6 11H22L19 20H3Z",
    "search": "M17 10A7 7 0 1 1 3 10A7 7 0 1 1 17 10M15 15 21 21",
    "settings": "M10 2H14L15 5 17 6 20 5 22 9 20 11V13L22 15 20 19 17 18 15 19 14 22H10L9 19 7 18 4 19 2 15 4 13V11L2 9 4 5 7 6 9 5ZM15.5 12A3.5 3.5 0 1 1 8.5 12A3.5 3.5 0 1 1 15.5 12",
    "plug": "M8 3V8M16 3V8M5 8H19V11A7 7 0 0 1 5 11ZM12 18V22",
    "keyboard": "M4 5H20Q22 5 22 7V17Q22 19 20 19H4Q2 19 2 17V7Q2 5 4 5ZM6 9H6.1M10 9H10.1M14 9H14.1M18 9H18.1M6 12H6.1M10 12H10.1M14 12H14.1M18 12H18.1M8 15H16",
    "tick": "M4 12 10 18 20 6",
    "plus": "M4 12H20M12 4V20",
    "trash": "M3 6H21M9 6V3H15V6M5 6 6 21H18L19 6M10 10V17M14 10V17",
    "volume": "M3.5 8.5H7L12 4.5V19.5L7 15.5H3.5Q2.5 15.5 2.5 14.5V9.5Q2.5 8.5 3.5 8.5ZM16 8.5A5 5 0 0 1 16 15.5M19 5.5A9.2 9.2 0 0 1 19 18.5",
    "library": "M3 4H7V20H3ZM11 4V20M14 5 18 4 22 19 18 20Z",
    "x_mark": "M5 5 19 19M19 5 5 19",
    "speed": "M4 19A10 10 0 1 1 20 19H4ZM6 13H7M8 8.5L8.7 9.2M12 6.5V7.5M12 14L17 9M13 14A1 1 0 1 1 11 14A1 1 0 1 1 13 14",
    "fit_range": "M3 4V20M21 4V20M5 12H19M9 8L5 12L9 16M15 8L19 12L15 16",
    "zoom_range": "M11 3A8 8 0 1 0 11 19A8 8 0 1 0 11 3M17 17L22 22M8 8V14M14 8V14",
    "filters": "M3 4H21L14 12V19L10 21V12Z",
    "copy": "M8 8H20V21H8ZM4 16V3H16",
    "expand": "M9 5L16 12L9 19",
    "collapse": "M5 9L12 16L19 9",
    "clock": "M22 12A10 10 0 1 1 2 12A10 10 0 1 1 22 12M12 6V12L16 14",
    "sidebar_right": "M3 4H21V20H3ZM15 4V20",
    "sidebar_left": "M3 4H21V20H3ZM9 4V20",
    "layout": "M3 4H21V20H3ZM3 10H21M10 10V20",
    "tree": "M4 4H10V10H4ZM7 10V18H14M14 15H20V21H14Z",
    "list": "M4 6H5M9 6H20M4 12H5M9 12H20M4 18H5M9 18H20",
    "grid": "M3 3H10V10H3ZM14 3H21V10H14ZM3 14H10V21H3ZM14 14H21V21H14Z",
    "undock": "M13 3H21V11M21 3L11 13M10 5H4V20H19V14",
    "dock": "M14 3V10H21M14 10L21 3M10 5H4V20H19V14",
    "back": "M11 5L4 12L11 19M5 12H20",
    "metadata": "M4 3H15L20 8V21H4ZM14 3V9H20M8 12H16M8 16H14",
    "columns": "M3 4H21V20H3ZM9 4V20M15 4V20",
    "check_box": "M3 3H21V21H3ZM7 12 10 15 17 8",
    "empty_box": "M3 3H21V21H3Z",
    "ucs": "M3 3H12L22 13 13 22 3 12ZM10 8A2 2 0 1 1 6 8A2 2 0 1 1 10 8",
    "ucs_wave": "M22 12A10 10 0 1 1 2 12A10 10 0 1 1 22 12ZM6.5 11V13M10.25 7V17M13.75 9V15M17.5 10.5V13.5",
    "analyzer": "M18 10A8 8 0 1 1 2 10A8 8 0 1 1 18 10M16 16L22 22M6 9V12M10 5V14M14 8V11",
    "clear_filters": "M3 4H21L13 13V19L9 21V13Z M17 16L22 21M22 16L17 21",
    "lock": "M5 10H19V21H5ZM8 10V7A4 4 0 0 1 16 7V10M12 14V17",
    "unlock": "M3 10H17V21H3ZM13 10V6A4 4 0 0 1 21 6V7M10 14V17",
    "minimize": "M4 12H20",
    "maximize": "M5 5H19V19H5Z",
    "restore": "M4 8H16V20H4ZM8 8V4H20V16H16",
    "reference_a": "M6 3H18Q21 3 21 6V18Q21 21 18 21H6Q3 21 3 18V6Q3 3 6 3ZM8 17 12 7 16 17M9.3 14H14.7",
    "reference_b": "M6 3H18Q21 3 21 6V18Q21 21 18 21H6Q3 21 3 18V6Q3 3 6 3ZM9 7H13A2.5 2.5 0 0 1 13 12H9ZM9 12H14A2.5 2.5 0 0 1 14 17H9Z",
    "refresh": "M21 4V10H15M3 20V14H9M21 10A9.2 9.2 0 0 0 4 7M3 14A9.2 9.2 0 0 0 20 17",
    "edit": "M4 15L16 3Q17 2 18 3L21 6Q22 7 21 8L9 20L3 21ZM14 5L19 10",
    "collection_add": "M4 5H20M4 11H13M4 17H10M17 13V21M13 17H21",
    "collection_remove": "M4 5H20M4 11H13M4 17H10M13 17H21",
    "clip_add": "M12 20H5Q3 20 3 18V6Q3 4 5 4H19Q21 4 21 6V11M7 11V13M11 8V16M15 10V12M18 14V22M14 18H22",
    "export": "M12 15V3M7 8L12 3L17 8M4 13V19Q4 21 6 21H18Q20 21 20 19V13",
    "variation": "M3 12H7C12 12 11 5 16 5H21M18 2L21 5L18 8M7 12C12 12 11 19 16 19H21M18 16L21 19L18 22",
    "layers": "M2 7L12 2L22 7L12 12ZM2 12L12 17L22 12M2 17L12 22L22 17",
    "audio_file": "M4 3H14L20 9V21H4ZM14 3V9H20M8 13V16M12 11V18M16 14V15",
    "adjust": "M3 6H7M11 6H21M7 4H11V8H7ZM3 17H13M17 17H21M13 15H17V19H13Z",
    "split": "M12 2V22M8 7H3V17H8M16 7H21V17H16",
    "merge": "M3 7H21V17H3ZM9 12H4M7 10L9 12L7 14M15 12H20M17 10L15 12L17 14",
    "shuffle": "M3 6H5C12 6 12 18 19 18H21M18 15L21 18L18 21M3 18H5Q8 18 10 15M14 9Q16 6 19 6H21M18 3L21 6L18 9",
}


@lru_cache(maxsize=128)
def renderer(symbol, color):
    if symbol in SYMBOLS:
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" stroke="{color}" fill="none" '
            f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{SYMBOLS[symbol]}</svg>'
        )
        return QSvgRenderer(svg.encode())
    fill = color if symbol in ("play", "pause", "stop", "star_fill", "swatch_fill") else "none"
    symbol = symbol.removesuffix("_fill")
    stroke = 2 if symbol in HISTORY_ICONS else 1.8
    return QSvgRenderer(
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24">'
            f'<path d="{PATHS[symbol]}" fill="{fill}" stroke="{color}" stroke-width="{stroke}" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>'
        ).encode()
    )


class Symbol(QIconEngine):
    def __init__(self, name, on_accent=False, signal_checked=False, muted=False, angle=0):
        super().__init__()
        self.name = name
        self.on_accent = on_accent
        self.signal_checked = signal_checked
        self.muted = muted
        self.angle = angle

    def clone(self):
        return Symbol(self.name, self.on_accent, self.signal_checked, self.muted, self.angle)

    def paint(self, painter, rect, mode, state):
        color = theme.colors.ink
        if self.muted:
            if mode == QIcon.Disabled:
                color = theme.colors.disabled
            elif theme.signal and mode in (QIcon.Active, QIcon.Selected):
                color = theme.SIGNAL_INK
            elif theme.signal and self.name == "trash":
                color = theme.SIGNAL_DANGER
            elif state == QIcon.On or mode in (QIcon.Active, QIcon.Selected):
                color = theme.highlight
            else:
                color = theme.colors.muted
        elif self.name in HISTORY_ICONS and mode in (QIcon.Normal, QIcon.Disabled):
            color = theme.history_icon_color(disabled=mode == QIcon.Disabled)
        elif mode == QIcon.Disabled:
            color = theme.colors.disabled
        elif theme.signal and (self.on_accent or (self.signal_checked and state == QIcon.On)):
            color = theme.SIGNAL_INK
        elif self.on_accent and theme.graphite:
            color = theme.colors.background
        elif self.name == "ucs_wave":
            color = theme.colors.ink if theme.colors == theme.PALETTES["light"] else "#ffffff"
        elif state == QIcon.On:
            color = theme.highlight
        painter.save()
        if self.angle:
            center = QRectF(rect).center()
            painter.translate(center)
            painter.rotate(self.angle)
            painter.translate(-center)
        renderer(self.name, color).render(painter, QRectF(rect))
        painter.restore()

    def scaledPixmap(self, size, mode, state, scale):
        pixmap = QPixmap(size * scale)
        pixmap.fill(Qt.transparent)
        with QPainter(pixmap) as painter:
            self.paint(painter, pixmap.rect(), mode, state)
        pixmap.setDevicePixelRatio(scale)
        return pixmap

    def pixmap(self, size, mode, state):
        return self.scaledPixmap(size, mode, state, 1)


@lru_cache(maxsize=160)
def icon(name, *, on_accent=False, signal_checked=False, muted=False, angle=0):
    if name not in PATHS and name not in SYMBOLS and name not in ("star_fill", "swatch_fill"):
        raise KeyError(name)
    return QIcon(Symbol(name, on_accent, signal_checked, muted, angle))


def menu_icon(name):
    return icon(name, muted=True)


# Keep scan and analysis distinct even with reduced motion or a monochrome theme.
for _frame in range(12):
    _y = 5 + 2 * abs(6 - _frame)
    PATHS[f"scan_{_frame}"] = (
        f"M3 8V4H8M16 4H21V8M3 16V20H8M16 20H21V16M4 {_y}H20"
    )
    _levels = (2, 3, 5, 7, 9, 8, 6, 4, 3, 5, 4, 3)
    PATHS[f"analysis_{_frame}"] = "".join(
        f"M{4 + 4 * i} {12 - level}v{2 * level}"
        for i, level in enumerate(_levels[(_frame + offset) % 12] for offset in (0, 2, 4, 6, 8))
    )


def library_job_icon(state, frame):
    if state == "queued":
        return icon("clock")
    return icon(f"scan_{frame}" if state == "scanning" else f"analysis_{frame}")
