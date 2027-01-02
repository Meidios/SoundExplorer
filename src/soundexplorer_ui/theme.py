"""Application design tokens, accessible accent variants and shared Qt styles."""

import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from PySide6.QtCore import QDir, QEvent, QObject, QPoint, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPainterPath, QPalette, QRegion
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QAbstractButton, QApplication, QComboBox, QSlider, QTabBar, QToolTip

from soundexplorer_services.preferences import DEFAULT_FONT_FAMILY, DEFAULT_FONT_SIZE


@dataclass(frozen=True)
class Colors:
    background: str
    surface: str
    field: str
    hover: str
    line: str
    control: str
    ink: str
    muted: str
    disabled: str
    warning: str


PALETTES = {
    "signal": Colors(
        "#0d1010", "#121616", "#1c2121", "#252b2b", "#333b3b", "#828e8b", "#e8ede9", "#aab4b3", "#788481", "#ffb475"
    ),
    "dark": Colors(
        "#141416", "#1b1b1d", "#252628", "#303135", "#34373c", "#777d86", "#eceef1", "#bfc4cd", "#747981", "#ffbf78"
    ),
    "light": Colors(
        "#f5f4f2", "#ffffff", "#f0efed", "#e9e8e5", "#d8d6d2", "#737880", "#191b20", "#414954", "#818792", "#944207"
    ),
    "contrast": Colors(
        "#000000", "#000000", "#101010", "#282828", "#aaaaaa", "#ffffff", "#ffffff", "#eeeeee", "#aaaaaa", "#ffff64"
    ),
    "graphite": Colors(
        "#1e1e1e", "#272727", "#343434", "#393939", "#3b3b39", "#91938d", "#f3f3ef", "#cccdc8", "#93958f", "#ffbc56"
    ),
}
DEFAULT_WAVE = ("#141416", "#1e2126", "#35393e", "#b9bdc4")
GRAPHITE_WAVE = ("#282828", "#2c2c2c", "#525252", "#d1d1d1")
CANVAS, RULER, WAVE_GRID, WAVE_TEXT = DEFAULT_WAVE
WAVE_CROSSFADE = "#ffab32"
REGION_RGB = (128, 203, 184)
DEFAULT_ACCENT = "#a8ddfd"
GRAPHITE_ACCENT = "#d8f5a9"
GRAPHITE_CURSOR = "#ffdb58"
GRAPHITE_WAVE_INK = "#d0d0d0"
GRAPHITE_EQ = "#88d8ed"
SIGNAL_ACCENT = "#bbff00"
SIGNAL_WAVE = ("#080a0a", "#171c1b", "#333b3b", "#b4bfbb")
SIGNAL_INK = "#080a0a"
SIGNAL_SAMPLES = "#d0dad4"
SIGNAL_CURSOR = "#ff582f"
SIGNAL_FADE = "#ffc955"
SIGNAL_EQ = "#66e2ed"
SIGNAL_ROW_LINE = "#212727"
SIGNAL_GRID_FONT = "Industrial GRID"
SIGNAL_DATA_FONT = "Industrial SIGNAL"
SIGNAL_DANGER = "#ff9390"
signal_region = "#263a14"
signal = False
graphite = False
TITLE, TAB, SEARCH, ROW, TRANSPORT = 38, 32, 40, 32, 44
GAP, INSET, RADIUS = 6, 10, 6
MENU_TEXT_INSET = 12
MAX_FONT_SIZE = 18
FONT_FALLBACKS = ("Noto Sans SC", "Microsoft YaHei UI", "Segoe UI")
colors = PALETTES["dark"]
highlight = DEFAULT_ACCENT
ACCENT_RGB = (168, 221, 253)
selection = "#32414a"
result_selection = "#374e5c"


@cache
def load_fonts():
    """Register the bundled faces once per process, after QApplication exists."""
    for path in sorted((Path(__file__).parent / "fonts").glob("*.ttf")):
        QFontDatabase.addApplicationFont(str(path))


def ui_font(family):
    load_fonts()
    font = QFont()
    font.setFamilies([family, *FONT_FALLBACKS])
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    return font


@cache
def tabular_font():
    font = ui_font(DEFAULT_FONT_FAMILY)
    font.setFeature(QFont.Tag("tnum"), 1)
    return font


def audio_readout(widget):
    # QSS supplies the theme size and family, QFont supplies the OpenType feature.
    widget.setProperty("audioReadout", True)
    widget.setFont(tabular_font())
    return widget


def numeric_font(widget, *, industrial=True):
    font = QFont(tabular_font())
    if signal and industrial:
        font.setFamilies([SIGNAL_DATA_FONT, "Cascadia Mono", "Consolas", DEFAULT_FONT_FAMILY, *FONT_FALLBACKS])
    font.setPixelSize(max(12, widget.font().pixelSize() - 1))
    return font


def blend(a, b, t):
    return QColor(*(round(x * (1 - t) + y * t) for x, y in zip(QColor(a).getRgb()[:3], QColor(b).getRgb()[:3]))).name()


def workspace_background():
    if signal:
        return SIGNAL_INK
    if graphite:
        return "#181818"
    if colors == PALETTES["dark"]:
        return blend(colors.background, "#000000", 0.22)
    return colors.background


def luminance(color):
    def linear(v):
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    return sum(k * linear(v) for k, v in zip((0.2126, 0.7152, 0.0722), QColor(color).getRgbF()[:3]))


def contrast(a, b):
    lo, hi = sorted((luminance(a), luminance(b)))
    return (hi + 0.05) / (lo + 0.05)


def history_icon_color(*, disabled):
    """FrameNote and ZipMerge caption colors, with the local high-contrast override."""
    if colors == PALETTES["contrast"]:
        return colors.disabled if disabled else colors.muted
    if colors == PALETTES["light"]:
        return "#75736f" if disabled else "#494947"
    return "#6e747c" if disabled else "#a5aab2"


def accent_key(mode):
    return f"{mode}_accent_color" if mode in ("graphite", "signal") else "accent_color"


@dataclass(frozen=True)
class SignalPalette:
    accent: str
    selection: str
    result: str
    region: str


def signal_palette(value):
    """Resolve a draft color without installing it or modifying the saved preference."""
    if not isinstance(value, str) or not QColor.isValidColorName(value):
        value = SIGNAL_ACCENT
    c = PALETTES["signal"]
    accent = next(
        tint for i in range(21)
        if contrast(tint := blend(value, "#ffffff", i / 20), c.hover) >= 5.5
    )
    if accent == SIGNAL_ACCENT:
        return SignalPalette(accent, "#293715", "#25311c", "#263a14")
    return SignalPalette(
        accent, blend(c.surface, accent, .16), blend(c.surface, accent, .12), blend(SIGNAL_INK, accent, .18)
    )


def configure(settings):
    global colors, highlight, selection, result_selection, signal_region, ACCENT_RGB
    global graphite, signal, CANVAS, RULER, WAVE_GRID, WAVE_TEXT, RADIUS
    mode = settings.get("theme", "graphite")
    colors = PALETTES.get(mode, PALETTES["dark"])
    graphite = mode == "graphite"
    signal = mode == "signal"
    CANVAS, RULER, WAVE_GRID, WAVE_TEXT = SIGNAL_WAVE if signal else GRAPHITE_WAVE if graphite else DEFAULT_WAVE
    RADIUS = 0 if signal else 10 if graphite else 6
    value = settings.get(accent_key(mode))
    if signal:
        palette = signal_palette(value)
        highlight, selection = palette.accent, palette.selection
        result_selection, signal_region = palette.result, palette.region
        ACCENT_RGB = QColor(highlight).getRgb()[:3]
        return
    if not isinstance(value, str) or not QColor.isValidColorName(value):
        value = GRAPHITE_ACCENT if graphite else DEFAULT_ACCENT
    # The waveform canvas stays dark in all modes.
    ACCENT_RGB = next(
        QColor(v).getRgb()[:3] for i in range(21) if contrast(v := blend(value, "#ffffff", i / 20), CANVAS) >= 4.5
    )
    if graphite and value == GRAPHITE_ACCENT:
        highlight = value
        selection = "#414d32"
        result_selection = "#465336"
        return
    light = colors == PALETTES["light"]
    strength = 0.46 if light else 0.42 if colors == PALETTES["contrast"] else 0.26
    for i in range(21):
        highlight = blend(value, colors.ink, i / 20)
        selection = blend(colors.surface, highlight, 0.15 if graphite else 0.17)
        # Preserve the accent hue while keeping muted metadata and active labels legible.
        tint = blend(value, highlight, 0.55) if light else highlight
        for step in range(21):
            result_selection = blend(colors.surface, tint, strength - step * 0.01)
            if contrast(colors.muted, result_selection) >= 4.5:
                break
        if min(contrast(highlight, bg) for bg in (colors.field, selection, colors.hover, result_selection)) >= 4.5:
            break


@cache
def signal_emblem():
    return QSvgRenderer(str(Path(__file__).with_name("signal-emblem.svg")))


def paint_stripes(painter, right, top, height, color):
    painter.save()
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(color))
    painter.setRenderHint(painter.RenderHint.Antialiasing)
    shift = round(height * .4)
    for i in range(3):
        x = right - 3 - i * 6
        painter.drawPolygon([
            QPoint(x, top), QPoint(x + 3, top),
            QPoint(x + 3 - shift, top + height), QPoint(x - shift, top + height),
        ])
    painter.restore()


def paint_emblem(view, painter, *, serial=False):
    """Draw only in unused viewport space. Never reserve layout height or cover rows."""
    viewport = view.viewport()
    width, height = viewport.width(), viewport.height()
    size = min(178 if serial else 148, width - 36)
    top = height - size - (55 if serial else 28)
    if size < 110 or top < 16 or view.verticalScrollBar().maximum() > 0:
        return
    if any(view.indexAt(QPoint(x, top - 12)).isValid() for x in (2, width // 2, width - 3)):
        return
    painter.save()
    left = (width - size) // 2
    signal_emblem().render(painter, QRectF(left, top, size, size))
    painter.setPen(QColor(colors.line))
    for x in (left - 2, left + size + 2):
        for y in (top - 2, top + size + 2):
            painter.drawLine(x - 4, y, x + 4, y)
            painter.drawLine(x, y - 4, x, y + 4)
    if serial:
        painter.drawLine(16, height - 40, width - 16, height - 40)
        font = numeric_font(view)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(highlight))
        painter.drawText(16, height - 16, "S/E 04")
        paint_stripes(painter, width - 16, height - 27, 12, highlight)
        if width >= 195:
            x = width - 118
            for bar in (2, 1, 1, 4, 2, 1, 2, 3, 1, 1, 2, 1, 4, 2, 1, 1, 1):
                painter.fillRect(x, height - 27, bar, 12, QColor(colors.disabled))
                x += bar + 2
    painter.restore()


class RoundedPanel(QObject):
    def eventFilter(self, widget, event):
        if event.type() in (QEvent.Resize, QEvent.StyleChange):
            if not RADIUS:
                widget.clearMask()
                return False
            path = QPainterPath()
            path.addRoundedRect(QRectF(widget.rect()), RADIUS, RADIUS)
            widget.setMask(QRegion(path.toFillPolygon().toPolygon()))
        return False


def round_panel(widget):
    widget.installEventFilter(RoundedPanel(widget))


def _caption(window):
    if not window or window.type() != Qt.Dialog:
        return
    from ctypes import byref, sizeof, windll, wintypes

    hwnd = wintypes.HWND(int(window.winId()))
    background = QColor(colors.background)
    # DWM uses COLORREF (BGR). Older Windows versions fall back to immersive dark mode.
    def colorref(color):
        return color.red() | color.green() << 8 | color.blue() << 16

    for attribute, value in (
        (20, int(background.lightness() < 128)),
        (35, colorref(background)),
        (36, colorref(QColor(colors.ink))),
    ):
        setting = wintypes.DWORD(value)
        windll.dwmapi.DwmSetWindowAttribute(hwnd, attribute, byref(setting), sizeof(setting))


def _keyboard_focus(previous, current):
    for widget in (previous, current):
        if not isinstance(widget, (QAbstractButton, QComboBox, QSlider, QTabBar)):
            continue
        keyboard = widget is current and widget.window().testAttribute(Qt.WA_KeyboardFocusChange)
        if bool(widget.property("keyboardFocus")) != keyboard:
            widget.setProperty("keyboardFocus", keyboard)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            widget.update()


def apply_window_theme(w, settings):
    configure(settings)
    app = QApplication.instance()
    if not app.property("workspaceTheme"):
        app.setProperty("workspaceTheme", True)
        QDir.setSearchPaths("seicons", [str(Path(__file__).parent)])
        app.focusChanged.connect(_keyboard_focus)
        if app.platformName() == "windows":
            app.focusWindowChanged.connect(_caption)
    c = colors
    size = max(9, min(MAX_FONT_SIZE, int(settings.get("font_size", DEFAULT_FONT_SIZE))))
    family = settings.get("font_family", DEFAULT_FONT_FAMILY).replace("'", "")
    # Standalone menus and dialogs can be outside the main window's QSS tree.
    font = ui_font(family)
    font.setPixelSize(size)
    if app.font() != font:
        app.setFont(font)
    # Widgets created before the application font was set can retain system hinting under QSS.
    w.setFont(font)
    palette = w.palette()
    for role, value in (
        (QPalette.Window, c.background),
        (QPalette.WindowText, c.ink),
        (QPalette.Text, c.ink),
        (QPalette.Base, c.surface),
        (QPalette.Button, c.field),
        (QPalette.ButtonText, c.ink),
        (QPalette.Highlight, selection),
        (QPalette.HighlightedText, c.ink),
        (QPalette.PlaceholderText, c.muted),
        (QPalette.ToolTipBase, c.surface),
        (QPalette.ToolTipText, c.ink),
    ):
        palette.setColor(role, QColor(value))
    QApplication.setPalette(palette)
    QToolTip.setPalette(palette)
    w.setPalette(palette)
    w.setStyleSheet(stylesheet(family, size))
    return size


def apply(w):
    was_signal = signal
    size = apply_window_theme(w, w._settings)
    w.wav._invalidate_waveform_layer()
    if was_signal or signal:
        w.space.layer = None
        w.space.update()
    # Keep the default 280 px splitter width even with wide fallback fonts.
    inspector_limit = 280 + (size - DEFAULT_FONT_SIZE) * 13
    w.infoPanel.setMinimumWidth(max(268, min(inspector_limit, w.eq.minimumSizeHint().width())))
    w.sidebar.setMinimumWidth(max(165, min(235, w.fontMetrics().horizontalAdvance("LIBRARIES") + 108)))
    w.folderTree.sync_motion()
    w.tbl.update_density()
    w.titleBar.setFixedHeight(max(TITLE, size + 20))
    w.tabBar.setFixedHeight(max(TAB, size + 16))
    w.inp.setFixedHeight(max(SEARCH, size + 22))
    w.transport.setMinimumHeight(max(TRANSPORT, size + 24))
    w.bMgr.setVisible(w._settings.get("show_lib_bar", True))
    w.tbl.horizontalHeader().viewport().update()
    w.viewSwitch.fit(w.width())
    w.refresh_transport()


def _graphite_style():
    return f"""
    #titleBar {{background:{colors.background};border-bottom-color:{colors.background};}}
    #sidebarSection,#inspectorPanel,#resultsPanel,#equalizer {{background:{colors.surface};border-radius:11px;}}
    #infoPanel,#details {{background:{colors.surface};}}
    #playerPanel {{background:{RULER};border-radius:12px;}}
    #sidebarH {{color:#deded9;}}
    QTableView#resultsTable {{background:#242424;alternate-background-color:#262626;}}
    QHeaderView::section {{background:#303030;border-right-color:#3c3c3c;border-bottom-color:#1c1c1c;color:#dededb;}}
    QLineEdit,QComboBox,QTextEdit,QPlainTextEdit,QAbstractSpinBox,#equalizer QDoubleSpinBox,
    QPushButton#referenceSlot {{background:#303030;border-color:#454545;border-radius:7px;}}
    QLineEdit#search {{background:#383838;border-color:#444444;border-radius:20px;placeholder-text-color:#cdcdca;}}
    QLineEdit#search:focus,#details QPlainTextEdit:focus {{border-color:#868882;}}
    #details QPlainTextEdit {{background:#2e2e2e;border-color:#424242;}}
    #details QLabel#product {{color:{highlight};}}
    #details QLabel#secondary {{color:#c2c3bd;}}
    QPushButton#disclosure {{background:#333333;border-radius:7px;color:#efefea;}}
    QPushButton#disclosure:hover {{background:#424242;}}
    QTabBar::tab:selected {{background:{selection};color:{highlight};border-color:transparent;border-radius:10px;}}
    QPushButton {{border-color:transparent;border-radius:8px;}}
    QPushButton#addClip:enabled {{background:{selection};color:{highlight};border-radius:10px;}}
    QPushButton#playPause:enabled {{background:{highlight};border-color:transparent;border-radius:18px;}}
    QPushButton#playPause:pressed {{background:{blend(highlight, colors.background, 0.16)};}}
    QLabel#secondary[playheadTime="true"] {{color:{GRAPHITE_CURSOR};}}
    QListWidget::item:selected,QTreeWidget::item:selected {{border-radius:8px;}}
    QScrollBar {{background:#242424;}}
    QScrollBar::handle {{background:#636461;border-radius:5px;}}
    QSlider::groove:horizontal,QSlider::groove:vertical {{background:#595a57;}}
    QSlider::sub-page:horizontal,QSlider::add-page:vertical {{background:{blend(highlight, colors.surface, 0.12)};}}
    """


def _signal_style():
    c = colors
    # A fixed-width notch never grows into long tab names or changes the hit area.
    return f"""
    #titleBar {{background:{SIGNAL_INK};}}
    #sidebarH,#section {{color:{c.ink};}}
    QMenu {{background:{c.surface};border:1px solid #56605e;}}
    QMenu::item:enabled:selected,QMenu#contextMenu::item:checked:enabled:selected {{
        color:{SIGNAL_INK};background:{c.ink};
    }}
    QMenu#titleMenu::item:enabled:selected {{color:transparent;}}
    QMenu::item:checked:enabled {{color:{highlight};}}
    QComboBox QAbstractItemView {{selection-background-color:{c.ink};selection-color:{SIGNAL_INK};}}
    QLabel#menuHeading {{
        color:{c.muted};font-family:'{SIGNAL_DATA_FONT}','{DEFAULT_FONT_FAMILY}',{','.join(FONT_FALLBACKS)};
        padding-left:10px;letter-spacing:1px;
    }}
    QPushButton#menuTrigger:hover {{background:{c.ink};color:{SIGNAL_INK};}}
    QPushButton#referenceSlot {{font-family:'{SIGNAL_GRID_FONT}','{DEFAULT_FONT_FAMILY}';font-weight:400;}}
    QPushButton#referenceSlot[assigned="true"] {{color:{SIGNAL_INK};background:{highlight};border-color:{highlight};}}
    QPushButton#clearReference {{background:{SIGNAL_INK};}}
    QPushButton#clearReference:hover {{background:{c.line};}}
    QPushButton#referenceSlot:hover,QPushButton#referenceSlot[assigned="true"]:hover {{
        color:{SIGNAL_INK};background:{c.ink};border-color:{c.ink};
    }}
    QTableView#resultsTable,QTableView#frozenName,LoopTable {{
        background:{c.background};alternate-background-color:{c.background};
    }}
    QHeaderView::section,QTableCornerButton::section {{background:#242a29;color:#cfd6d2;}}
    #preferencesCard {{background:{c.field};}}
    QLineEdit,QTextEdit,QPlainTextEdit,QComboBox,QAbstractSpinBox {{border-color:#444e4c;}}
    QLineEdit:focus,QAbstractSpinBox:focus,QTextEdit:focus,QPlainTextEdit:focus {{border-color:{c.ink};}}
    QTabBar::tab:selected,QPushButton#takeMode:checked {{
        background:{highlight};color:{SIGNAL_INK};border-color:transparent;
        background-image:url(seicons:signal-cut.svg);background-position:top right;background-repeat:no-repeat;
        background-clip:padding;
    }}
    QPushButton#closeTab:pressed {{background:{c.muted};}}
    QPushButton#viewSegment:checked {{color:{SIGNAL_INK};}}
    QPushButton#viewSegment[keyboardFocus="true"]:focus:checked {{border-color:{SIGNAL_INK};}}
    QPushButton#playPause:enabled,QPushButton#savePreferences:enabled {{
        background:{highlight};color:{SIGNAL_INK};border-color:transparent;
    }}
    QPushButton#playPause:enabled:hover,QPushButton#savePreferences:enabled:hover {{background:{c.ink};}}
    QPushButton#playPause:enabled:pressed,QPushButton#savePreferences:enabled:pressed {{background:{c.muted};}}
    QPushButton#addClip:enabled {{background:{c.field};color:{highlight};border-color:{highlight};}}
    QPushButton#addClip:enabled:hover {{background:{selection};}}
    QPushButton#addClip:enabled:pressed {{background:{c.background};}}
    QPushButton#addClip[loopOutput="true"]:enabled {{background:{highlight};color:{SIGNAL_INK};}}
    QPushButton#addClip[loopOutput="true"]:enabled:hover {{background:{c.ink};}}
    QPushButton#addClip[loopOutput="true"]:enabled:pressed {{background:{c.muted};}}
    QPushButton#addClip[generateAction="true"]:enabled {{
        background:{highlight};color:{SIGNAL_INK};border-color:transparent;font-weight:600;
        background-image:url(seicons:signal-cut.svg);background-position:top right;background-repeat:no-repeat;
        background-clip:padding;
    }}
    QPushButton#addClip[generateAction="true"]:enabled:hover {{background-color:{c.ink};}}
    QPushButton#addClip[generateAction="true"]:enabled:pressed {{background-color:{c.muted};}}
    QPushButton#clearBatch:enabled {{color:{SIGNAL_DANGER};background:{c.surface};border-color:#71413f;}}
    QPushButton#clearBatch:enabled:hover {{background:#842e35;color:{c.ink};border-color:{SIGNAL_DANGER};}}
    QPushButton#clearBatch:enabled:pressed {{background:#58252a;color:{c.ink};}}
    QPushButton#loopPlay:enabled {{border-color:{highlight};color:{highlight};}}
    QLabel#loopDuration {{color:{highlight};}}
    QPushButton[keyboardFocus="true"]:focus,QCheckBox[keyboardFocus="true"]:focus,
    QComboBox[keyboardFocus="true"]:focus,QSlider[keyboardFocus="true"]:focus {{border-color:{c.ink};}}
    QPushButton#playPause[keyboardFocus="true"]:focus,QPushButton#primary[keyboardFocus="true"]:focus,
    QPushButton#addClip[loopOutput="true"][keyboardFocus="true"]:focus,
    QPushButton#addClip[generateAction="true"][keyboardFocus="true"]:focus,
    QPushButton#referenceSlot[assigned="true"][keyboardFocus="true"]:focus,
    QPushButton#takeMode[keyboardFocus="true"]:focus:checked,QTabBar[keyboardFocus="true"]::tab:selected,
    QPushButton#savePreferences[keyboardFocus="true"]:focus {{border-color:{SIGNAL_INK};}}
    QWidget[audioReadout="true"],#digits {{
        font-family:'{SIGNAL_DATA_FONT}','Cascadia Mono','Consolas','{DEFAULT_FONT_FAMILY}',{','.join(FONT_FALLBACKS)};
    }}
    QLabel#secondary[playheadTime="true"] {{color:{SIGNAL_CURSOR};}}
    LoopTable::item {{padding:1px 0;}}
    LoopTable::item:selected {{background:{highlight};color:{SIGNAL_INK};}}
    QCheckBox::indicator:checked,QAbstractItemView::indicator:checked {{
        background:{highlight};image:url(seicons:signal-check.svg);border:1px solid transparent;
    }}
    QAbstractItemView::indicator:unchecked {{background:{c.field};border:1px solid {c.control};}}
    LoopTable::indicator:checked:selected {{border:1px solid {SIGNAL_INK};}}
    LoopTable::indicator:unchecked:selected {{background:transparent;border:1px solid {SIGNAL_INK};}}
    QCheckBox::indicator:checked:disabled,QAbstractItemView::indicator:checked:disabled {{background:{c.disabled};}}
    QListWidget::item:selected,QTreeWidget::item:selected,#settingsNav::item:selected {{
        background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0.012 {highlight},stop:0.013 {selection});
    }}
    QScrollBar::handle {{background:#65716e;}}
    QScrollBar::handle:hover {{background:{c.muted};}}
    QSlider::groove:horizontal,QSlider::groove:vertical {{background:#48534f;}}
    QProgressBar {{color:{c.ink};}}
    QProgressBar::chunk {{background:{blend(c.surface, highlight, 0.30)};}}
    QProgressBar[textVisible="false"]::chunk,QProgressBar#updateProgress::chunk {{background:{highlight};}}
    """


def stylesheet(family, size):
    c = colors
    danger = "#ff9399" if c == PALETTES["light"] else "#a22b39"
    reference_blue = "#aedaff" if c == PALETTES["light"] else "#185e99"
    reference_edge = "#327bb4" if c == PALETTES["light"] else "#74baff"
    small = max(12, size - 2)
    list_size = max(9, size - 1)
    fallbacks = ",".join(f"'{name}'" for name in FONT_FALLBACKS)
    if signal:
        reference_blue, reference_edge = selection, highlight
    save_style = ""
    if c == PALETTES["light"]:
        save_style = f"""
        QPushButton#savePreferences {{background:{highlight};color:{c.background};border-color:{highlight};}}
        QPushButton#savePreferences:hover {{background:{c.ink};}}
        QPushButton#savePreferences:pressed {{background:{c.muted};}}
        """
    style = f"""
    {save_style}
    QWidget {{color:{c.ink}; font-family:'{family}',{fallbacks},sans-serif; font-size:{size}px;
        selection-background-color:{selection}; selection-color:{c.ink};}}
    QMainWindow,QDialog,QMenu,QToolTip,#workspace {{background:{c.background};}}
    #titleBar,#sidebarSection,#infoPanel,#details,QTabWidget::pane,QScrollArea,QMenu,QToolTip {{background:{c.surface};}}
    #workspace,#sidebar {{background:{workspace_background()};}}
    QLabel#toast {{background:{c.field};border:1px solid {c.control};border-radius:7px;padding:8px 12px;}}
    #sidebarSection,#equalizer,#inspectorPanel,#resultsPanel,#playerPanel {{
        background:{c.surface};border:{'1px solid ' + c.line if c == PALETTES['contrast'] else 'none'};border-radius:{RADIUS}px;
    }}
    #inspectorTabs::tab {{min-height:20px;margin:0 2px;padding:4px 1px;}}
    #ucsBrowser {{background:{c.surface};}}
    #ucsBrowser QTreeWidget::item {{padding:4px 2px;margin:1px 0;}}
    #ucsBrowser QTreeWidget#ucsFiles::item {{padding:5px 2px;margin:0;border-radius:0;}}
    QTreeWidget#ucsFiles::item:selected {{background:{selection};border-radius:0;}}
    #equalizer QDoubleSpinBox {{background:{c.field};border:1px solid {c.line};border-radius:4px;padding:3px;}}
    #equalizer QPushButton {{padding:3px;}}
    #equalizer QComboBox {{padding:3px 2px;border-radius:4px;}}
    #equalizer QCheckBox {{spacing:3px;}}
    #titleBar {{border-bottom:1px solid {c.line};}}
    #settingsNav,#settingsPane {{background:{c.surface};border:1px solid {c.line};border-radius:12px;}}
    #settingsScroll,#preferencesPage {{border:none;background:{c.surface};}}
    #preferencesCard {{background:{blend(c.surface, c.field, 0.7)};border:1px solid {c.line};border-radius:9px;}}
    #preferencesHeading {{color:{c.muted};font-size:{list_size}px;padding-top:3px;}}
    #supportHeading {{font-size:{max(14, size)}px;font-weight:600;}}
    #productName {{font-size:{max(20, size + 6)}px;font-weight:600;}}
    #supportTitle,#recordedKey {{font-size:{max(16, size + 2)}px;font-weight:600;}}
    #guideBody {{color:{c.muted};font-size:{max(12, list_size)}px;}}
    #supportDivider {{background:{c.line};}}
    #shortcutOverlay,#updateOverlay {{background:rgba(0,0,0,105);}}
    #shortcutDialog,#updatePanel {{background:{c.surface};border:1px solid {c.control};border-radius:12px;}}
    #updateNotes,#updateBody {{background:{c.surface};border:none;}}
    QLabel#updateVersion {{color:{highlight};font-size:{max(17, size + 3)}px;font-weight:600;}}
    QProgressBar#updateProgress {{border:none;background:{c.field};border-radius:4px;}}
    QProgressBar#updateProgress::chunk {{background:{highlight};border-radius:4px;}}
    #keyRecorder {{background:{c.field};border:1px solid {c.line};border-radius:7px;}}
    #keyRecorder:focus {{border-color:{c.muted};}}
    #fixedKey {{color:{c.muted};padding:0 10px;}}
    QPushButton#keyBinding {{min-width:50px;padding:4px 10px;border-radius:7px;}}
    #settingsScroll QLineEdit#keySearch:focus,#settingsScroll QPlainTextEdit#reportDraft:focus {{border-color:{c.muted};}}
    #settingsNav {{padding:6px 0;}}
    #settingsNav::item {{padding:7px 6px;margin:1px 6px;}}
    #settingsNav::item:selected {{color:{highlight};background:{selection};border-radius:6px;}}
    #settingsPane #settingsFooter {{border-top:1px solid {c.line};}}
    QComboBox:disabled,QAbstractSpinBox:disabled,QLineEdit:disabled {{color:{c.disabled};background:{c.surface};}}
    QComboBox QAbstractItemView {{background:{c.surface};selection-background-color:{selection};selection-color:{highlight};border:1px solid {c.control};}}
    #menuTrigger {{padding:1px 7px;font-weight:500;}}
    QTabWidget::pane {{border:1px solid {c.line};}}
    QTabWidget > QWidget {{background:{c.surface};}}
    #product {{font-weight:600;}}
    #sidebarSection > QAbstractItemView {{background:transparent;}}
    #sidebarSection QAbstractItemView,#clipList,#details QLabel,#details QPlainTextEdit {{font-size:{list_size}px;}}
    #details #infoSection {{background:{blend(c.surface, c.field, 0.42)};border:1px solid {c.line};border-radius:{RADIUS}px;}}
    #sidebarH,#section {{font-weight:600; font-size:{small}px; color:{c.muted};letter-spacing:1px;}}
    #section {{padding:10px 0 4px;border-bottom:1px solid {c.line};}}
    #secondary,#artwork {{color:{c.muted};font-size:{small}px;}}
    #digits,#volumeReadout {{color:{c.muted};font-size:{small}px;}}
    QLabel#volumeReadout {{background:{c.field};color:{c.ink};border:1px solid {c.control};border-radius:6px;}}
    QWidget[audioReadout="true"] {{font-family:'{DEFAULT_FONT_FAMILY}',{fallbacks},sans-serif;}}
    QToolTip {{font-size:{small}px;color:{c.ink};background-color:{c.surface};}}
    #warning {{color:{c.warning};}}
    QMenu,QToolTip {{padding:4px;border:1px solid {c.control};border-radius:8px;}}
    QMenu::item {{padding:6px 24px 6px {MENU_TEXT_INSET}px;border-radius:4px;}}
    QMenu::separator {{height:1px;background:{c.line};margin:4px;}}
    QMenu::item:selected {{background:{selection};color:{highlight};}}
    QMenu::item:disabled,QPushButton:disabled {{color:{c.disabled};}}
    QMenu#titleMenu::item {{color:transparent;}}
    QMenu#contextMenu {{menu-scrollable:1;}}
    QMenu#contextMenu::item {{padding:6px 22px 6px 16px;}}
    QMenu#contextMenu::icon {{left:10px;}}
    QMenu#contextMenu::item:checked:enabled {{color:{highlight};}}
    QLabel#menuHeading {{
        font-size:{max(10, size - 2)}px;font-weight:500;color:{blend(c.muted, highlight, .24)};
        margin:4px 8px 0;padding:5px 3px 2px;border-top:1px solid {c.line};
    }}
    QMenu#contextMenu[dense="true"]::item {{padding:4px 22px 4px 16px;}}
    QMenu[dense="true"] QLabel#menuHeading {{margin-top:2px;padding-top:3px;}}
    QLabel#menuHeading[first="true"] {{border:none;margin-top:0;padding-top:2px;}}
    QLineEdit,QComboBox,QTextEdit,QTextBrowser,QPlainTextEdit {{background:{c.field};border:1px solid {c.control};border-radius:{RADIUS}px;padding:4px 6px;}}
    #creationParameter QAbstractSpinBox {{padding:2px 22px 2px 6px;}}
    QFrame#laneColor {{border-radius:2px;background-color:{c.muted};}}
    #creationParameter QComboBox {{padding:3px 6px 4px;}}
    QComboBox {{combobox-popup:0;}}
    QComboBox::drop-down {{subcontrol-origin:padding;subcontrol-position:center right;width:18px;border:none;background:transparent;}}
    QComboBox::down-arrow {{image:url(seicons:chevron-down.svg);width:14px;height:14px;}}
    QComboBox QLineEdit {{background:transparent;border:none;padding:0;}}
    QLineEdit:focus,QAbstractSpinBox:focus,QPlainTextEdit:focus,QTextEdit:focus {{border-color:{highlight};}}
    QAbstractSpinBox {{background:{c.field};border:1px solid {c.control};border-radius:{RADIUS}px;padding:4px 22px 4px 6px;}}
    QAbstractSpinBox::up-button,QAbstractSpinBox::down-button {{
        subcontrol-origin:border;width:20px;border:none;background:transparent;}}
    QAbstractSpinBox::up-button {{subcontrol-position:top right;}}
    QAbstractSpinBox::down-button {{subcontrol-position:bottom right;}}
    QAbstractSpinBox::up-button:hover,QAbstractSpinBox::down-button:hover {{background:{c.hover};}}
    QAbstractSpinBox::up-arrow {{image:url(seicons:chevron-up.svg);width:14px;height:14px;}}
    QAbstractSpinBox::down-arrow {{image:url(seicons:chevron-down.svg);width:14px;height:14px;}}
    AccentCheckBox::indicator:checked {{background:transparent;border:1px solid transparent;}}
    QCheckBox::indicator:unchecked,QListWidget::indicator:unchecked {{background:{c.field};border:1px solid {c.control};border-radius:3px;}}
    QCheckBox::indicator:hover,QListWidget::indicator:hover {{border-color:{c.ink};}}
    QCheckBox {{spacing:6px;border:1px solid transparent;border-radius:3px;}}
    QCheckBox:disabled {{color:{c.disabled};}}
    QLineEdit {{placeholder-text-color:{c.muted};selection-background-color:{highlight};selection-color:{c.background};}}
    QLineEdit#search {{padding:0 10px;}}
    QLineEdit#rename {{padding:0 3px;}}
    QPushButton {{background:{c.field};border:1px solid {c.line};border-radius:{RADIUS}px;padding:5px 10px;}}
    QPushButton:flat {{background:transparent;border-color:transparent;padding:0;}}
    QPushButton:hover {{background:{c.hover};}}
    QPushButton[pointerHover="true"]:hover:!checked:!pressed {{background:transparent;}}
    QPushButton:checked,QPushButton[playing="true"],QPushButton[themeColor="true"] {{color:{highlight}; background:{selection};border-color:{selection};}}
    QPushButton[playing="true"] {{border-color:{highlight};}}
    QPushButton:checked:hover {{border-color:{c.control};}}
    QPushButton:pressed {{background:{c.background};}}
    QPushButton#disclosure {{text-align:left;font-weight:600;color:{c.ink};background:{c.field};border-color:transparent;padding:5px 4px;}}
    QPushButton#disclosure:hover {{background:{c.hover};}}
    QPushButton#primary {{font-weight:600;background:{highlight};color:{c.background};border-color:{highlight};}}
    QPushButton#primary:hover {{background:{c.ink};}}
    QPushButton#primary:pressed {{background:{c.muted};}}
    QPushButton#clearBatch:enabled {{background:{danger};color:{c.ink};border-color:{blend(danger, c.ink, .15)};}}
    QPushButton#clearBatch:enabled:hover {{background:{blend(danger, c.ink, .10)};}}
    QPushButton#clearBatch:enabled:pressed {{background:{blend(danger, c.surface, .25)};}}
    QPushButton#viewSegment {{background:transparent;border-color:transparent;border-radius:7px;color:{c.muted};}}
    QPushButton#viewSegment:hover {{color:{c.ink};}}
    QPushButton#updateCapsule {{background:{selection};color:{highlight};border:1px solid {selection};
        border-radius:12px;min-height:22px;padding:0 11px;font-size:{small}px;font-weight:600;}}
    QPushButton#updateCapsule:hover {{border-color:{highlight};}}
    QPushButton#updateCapsule:pressed {{background:{c.control};}}
    QPushButton#viewSegment:checked {{color:{highlight};font-weight:600;}}
    QPushButton#viewSegment[keyboardFocus="true"]:focus {{border-color:{c.muted};}}
    QPushButton#closeTab {{padding:0 6px 0 0;}}
    QPushButton#closeWindow:hover {{background:#c52b40;}}
    QPushButton#waveChannel {{padding:0;border-radius:5px;background:{CANVAS};color:{WAVE_TEXT};border:1px solid {WAVE_GRID};}}
    QPushButton#waveChannel:hover {{color:white;border-color:{WAVE_TEXT};}}
    QPushButton#waveChannel:checked {{background:{WAVE_GRID};color:{WAVE_TEXT};text-decoration:line-through;}}
    QPushButton#referenceSlot {{padding:0;font-weight:600;background:{c.field};color:{c.muted};border-color:{c.control};}}
    QPushButton#referenceSlot:hover {{background:{c.hover};color:{c.ink};}}
    QPushButton#referenceSlot[assigned="true"] {{background:{reference_blue};color:{c.ink};border-color:{reference_edge};}}
    QPushButton#referenceSlot[assigned="true"]:hover {{background:{blend(reference_blue, c.ink, 0.08)};}}
    QPushButton#referenceSlot:pressed {{border-color:{c.ink};}}
    QPushButton#clearReference {{padding:0;background:transparent;border-color:transparent;border-radius:4px;}}
    QPushButton#clearReference:hover {{background:{blend(reference_blue, c.ink, 0.18)};}}
    QPushButton#clearReference:pressed {{background:{blend(reference_blue, c.background, 0.26)};}}
    QGroupBox {{margin-top:10px;padding-top:10px;border:1px solid {c.line};border-radius:{RADIUS}px;}}
    QGroupBox::title {{subcontrol-origin:margin;left:8px;padding:0 4px;}}
    QAbstractItemView {{background:{c.surface};alternate-background-color:{c.field}; border:1px solid transparent;outline:none;}}
    QListWidget::item,QTreeWidget::item {{padding:5px 6px;margin:1px 4px;border-radius:5px;}}
    QListWidget::item:hover,QTreeWidget::item:hover {{background:{c.hover};}}
    QListWidget::item:selected,QTreeWidget::item:selected {{background:{selection};color:{highlight};}}
    QTableView {{font-size:{list_size}px;gridline-color:{c.line};alternate-background-color:{blend(c.surface, c.field, 0.48)};}}
    QTableView#frozenName {{border:none;border-right:1px solid {c.control};}}
    QTableView::item {{padding:1px 4px;border:none;}}
    QHeaderView {{font-size:{list_size}px;font-weight:500;}}
    QHeaderView::section,QTableCornerButton::section {{background:{c.field};border:0;border-right:1px solid {c.line};border-bottom:1px solid {c.line};padding:6px 4px;color:{c.muted};}}
    QHeaderView::section:hover {{background:{c.hover};color:{c.ink};}}
    QTabBar::tab {{background:transparent;border:1px solid transparent;padding:4px 10px;color:{c.muted};border-radius:{RADIUS}px;margin-right:3px;}}
    QTabBar#workTabs::tab {{min-height:20px;}}
    QTabBar::tab:hover {{background:{c.hover};}}
    QTabBar::tab:selected {{background:{c.field};color:{c.ink};border-bottom:2px solid {highlight};}}
    QSlider {{border:1px solid transparent;border-radius:4px;}}
    QSlider::groove:horizontal {{height:4px;background:{c.control};border-radius:2px;}}
    QSlider::handle:horizontal {{width:12px;margin:-4px 0;background:{c.ink};border-radius:6px;}}
    QSlider::sub-page:horizontal,QSlider::add-page:vertical {{background:{highlight};border-radius:2px;}}
    QSlider::groove:vertical {{width:4px;background:{c.control};border-radius:2px;}}
    QSlider::handle:vertical {{height:12px;margin:0 -4px;background:{c.ink};border-radius:6px;}}
    QSplitter::handle {{background:transparent;border:none;}}
    QScrollArea {{border:none;}}
    QTableView {{border:1px solid {c.line};border-radius:{RADIUS}px;}}
    QTableView#resultsTable {{border:none;}}
    QListWidget#clipMatches {{background:{c.field};border:none;border-radius:{RADIUS}px;}}
    QListWidget#clipMatches::item {{color:{highlight};padding:0 6px;}}
    QScrollArea#infoPanel QPlainTextEdit:focus {{border-color:{c.control};}}
    QPushButton[keyboardFocus="true"]:focus,QCheckBox[keyboardFocus="true"]:focus,
    QComboBox[keyboardFocus="true"]:focus,QSlider[keyboardFocus="true"]:focus,
    QTabBar[keyboardFocus="true"]::tab:selected {{border-color:{c.muted};}}
    QScrollBar {{background:{c.background};border:none;}}
    QScrollBar:vertical {{width:10px;}} QScrollBar:horizontal {{height:10px;}}
    QScrollBar::handle {{background:{c.control};border-radius:4px;min-width:24px;min-height:24px;}}
    QScrollBar::add-line:horizontal,QScrollBar::sub-line:horizontal {{width:0;}}
    QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical {{height:0;}}
    QScrollBar::add-page,QScrollBar::sub-page {{background:transparent;}}
    QProgressBar {{background:{c.field};border:1px solid {c.control};border-radius:4px;text-align:center;}}
    QProgressBar::chunk {{background:{highlight};border-radius:3px;}}
    {_graphite_style() if graphite else ""}
    """
    if signal:
        # Keep the exact same QSS box metrics, including on popups and editor subcontrols.
        return re.sub(r"border-radius:\d+px", "border-radius:0px", style) + _signal_style()
    return style
