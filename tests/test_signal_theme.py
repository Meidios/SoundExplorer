"""SIGNAL / 04 is opt-in and must not leak style or change the workspace."""
import re

import numpy as np
import pytest
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtGui import QFontDatabase, QFontInfo
from PySide6.QtWidgets import QApplication, QTableWidgetItem
from test_frontend import app_module, rows, wait_results, window  # noqa: F401

from soundexplorer_core.creation import Selection
from soundexplorer_core.layers import composition, layer
from soundexplorer_ui import motion, theme
from soundexplorer_ui.chrome import ShortcutMenu, menu_section
from soundexplorer_ui.creation_timeline import Arrangement
from soundexplorer_ui.icons import menu_icon
from soundexplorer_ui.loop_controls import LoopTable
from soundexplorer_ui.results import COL_DESCRIPTION, COL_FILENAME, TableSelection
from soundexplorer_ui.waveform import Waveform


def pixel(image, x, y):
    scale = image.devicePixelRatio()
    return image.pixelColor(round(x * scale), round(y * scale)).name()


def test_signal_appearance_apply_and_restore(window, app_module, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    assert window._settings["theme"] == "graphite"
    window._settings.update(accent_color="#ad55ef", graphite_accent_color="#abcdef")
    dialog = app_module.SettingsDialog(
        window._settings, window, paths=app_module.RUNTIME_PATHS, persist=app_module.save_config
    )
    dialog.applied.connect(lambda: window._apply_settings(dialog))
    modes, colors = dialog.cbTheme, dialog.cbColor
    assert modes.findText("SIGNAL / 04") == modes.findData("signal") >= 0
    modes.setCurrentIndex(modes.findData("signal"))
    assert colors.currentData() == theme.SIGNAL_ACCENT
    colors.setCurrentIndex(colors.findData("#8e2d2d"))
    for mode, saved in (("dark", "#ad55ef"), ("graphite", "#abcdef"), ("signal", "#8e2d2d")):
        modes.setCurrentIndex(modes.findData(mode))
        assert colors.currentData() == saved
    assert dialog.apply()
    assert theme.signal and theme.contrast(theme.highlight, theme.SIGNAL_INK) >= 4.5
    saved = app_module.load_config()
    assert saved["theme"] == "signal" and saved["signal_accent_color"] == "#8e2d2d"
    assert saved["accent_color"] == "#ad55ef" and saved["graphite_accent_color"] == "#abcdef"
    modes.setCurrentIndex(modes.findData("light"))
    dialog.reject()
    assert app_module.load_config()["theme"] == "signal"


@pytest.mark.parametrize("mode", ["dark", "light", "contrast", "graphite"])
def test_signal_round_trip(window, mode):  # noqa: F811
    wait_results(window, 0)
    window.resize(1440, 850)
    wave = window.wav
    wave.load_summary([[.75, -.75]] * 100, 48000, 1)
    wave.timeline.select(12000, 40000)
    wave.set_pos(.5)

    def switch(value):
        window._settings["theme"] = value
        window._apply_theme()
        QApplication.processEvents()
        return window._gather_layout(), window.styleSheet(), wave.grab().toImage()

    layout, style, before = switch(mode)
    signal_layout, _, image = switch("signal")
    assert theme.signal_emblem().isValid() and theme.RADIUS == 0
    assert theme.highlight == theme.SIGNAL_ACCENT
    assert image != before
    mid = (wave.ruler_height + wave.height()) // 2
    assert pixel(image, wave.width() // 2 + 1, mid) == theme.SIGNAL_CURSOR
    assert pixel(image, wave.width() // 3, mid) != pixel(image, wave.width() // 6, mid)
    cache = wave._signal_tint.cacheKey()
    wave.set_pos(.6)
    wave.grab()
    assert wave._signal_tint.cacheKey() == cache
    wave.set_pos(.5)
    restored, style2, after = switch(mode)
    assert style == style2 and before == after and not theme.signal
    assert wave._signal_tint is None
    for key in ("hSplit", "vSplit", "centerRight", "sbSplit", "columns", "compact_rows"):
        assert layout[key] == signal_layout[key] == restored[key]


def test_retained_waveform_switches_palette_without_mutating_spectrum(window):  # noqa: F811
    wave = Waveform(window)
    wave.resize(600, 180)
    bins = round(wave.width() * wave.devicePixelRatioF())
    colors = np.full((bins, 3), 120, dtype=np.float32)
    colors[bins // 2:] = (40, 80, 170)
    colors.setflags(write=False)
    wave.load_summary([[.6, -.6]] * bins, 48000, 1, colors=colors)
    wave.timeline.select(2000, 45000)
    before = wave.grab().toImage()
    window._settings["theme"] = "signal"
    window._apply_theme()
    assert wave.grab().toImage() != before
    assert wave._signal_spectral and wave._signal_tint is not None
    assert np.all(colors[:bins // 2] == 120)
    window._settings["theme"] = "graphite"
    window._apply_theme()
    assert wave.grab().toImage() == before
    assert wave._signal_tint is None


def test_signal_current_row_selection_and_match(window):  # noqa: F811
    wait_results(window, 0)
    window._settings.update(theme="signal", auto_play=False)
    window._apply_theme()
    table = window.tbl
    items = rows(3)
    state = TableSelection(tuple(item["path"] for item in items), items[1]["path"])
    table.set_rows(items, state)
    table.set_playing_path(items[1]["path"])
    table.match_pattern = re.compile("Test")
    table.model().notes[items[1]["path"]] = (4, "", "", True)
    QApplication.processEvents()

    def backgrounds():
        image = table.viewport().grab().toImage()
        x = table.columnViewportPosition(COL_FILENAME) + 5
        return [pixel(image, x, table.rowViewportPosition(i) + 2) for i in range(3)]

    assert backgrounds() == [theme.result_selection, theme.highlight, theme.result_selection]
    table.selectionModel().setCurrentIndex(table.model().index(2, COL_FILENAME), QItemSelectionModel.NoUpdate)
    assert backgrounds() == [theme.result_selection, theme.result_selection, theme.highlight]
    assert table.snapshot().paths == state.paths

    table.pin_name = True
    table.setColumnWidth(COL_FILENAME, table.viewport().width())
    table.horizontalScrollBar().setValue(table.horizontalScrollBar().maximum())
    table.sync_frozen()
    pinned = table.frozen
    assert pinned.isVisible()
    image = pinned.viewport().grab().toImage()
    assert pixel(image, 6, pinned.rowViewportPosition(2) + 2) == theme.highlight
    assert pixel(image, 1, pinned.rowViewportPosition(1) + 2) == theme.highlight
    assert pixel(image, 6, pinned.rowViewportPosition(1) + 2) == theme.result_selection


def test_signal_draft_uses_live_resolver_without_changing_workspace(window, app_module, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    before = (theme.highlight, theme.selection, theme.signal, theme.ACCENT_RGB, window.styleSheet())
    dialog = app_module.SettingsDialog(window._settings, window, paths=app_module.RUNTIME_PATHS)
    preview = dialog.signalPreview
    assert preview.isHidden()
    dialog.cbTheme.setCurrentIndex(dialog.cbTheme.findData("signal"))
    assert not preview.isHidden()
    for value in (theme.SIGNAL_ACCENT, "#8e2d2d", "#2d5a8e", "#8e7a2d"):
        dialog.cbColor.setCurrentIndex(dialog.cbColor.findData(value))
        assert preview.source == value and preview.draft == theme.signal_palette(value)
        assert preview.ratio == pytest.approx(theme.contrast(theme.SIGNAL_INK, preview.draft.accent))
        assert preview.ratio >= 4.5
        preview.resize(388, 116)
        image = preview.grab().toImage()
        assert pixel(image, 12, 43) == pixel(image, 14, 80) == preview.draft.accent
        assert pixel(image, 50 + (preview.width() - 60) // 3, 75) == preview.draft.region
        assert pixel(image, 11, 12) == value
    assert preview.source != preview.draft.accent
    dialog.cbTheme.setCurrentIndex(dialog.cbTheme.findData("graphite"))
    assert preview.isHidden()
    dialog.reject()
    assert (theme.highlight, theme.selection, theme.signal, theme.ACCENT_RGB, window.styleSheet()) == before
    assert window._settings["theme"] == "graphite"


def test_signal_playback_and_matches_have_different_ink(window):  # noqa: F811
    wait_results(window, 0)
    window._settings.update(theme="signal", auto_play=False)
    window.resize(1500, 800)
    window._apply_theme()
    table = window.tbl
    items = [dict(row, descr="Test hit") for row in rows(3)]
    table.set_rows(items, TableSelection((items[2]["path"],), items[2]["path"]))
    table.set_playing_path(items[0]["path"])
    table.match_pattern = re.compile("Test")
    QApplication.processEvents()
    assert QFontInfo(theme.numeric_font(table)).family() == theme.SIGNAL_DATA_FONT
    assert theme.SIGNAL_GRID_FONT in QFontDatabase.families()

    def inks(row, col):
        rect = table.visualRect(table.model().index(row, col)).adjusted(0, 2, -1, -2)
        image = table.viewport().grab(rect).toImage()
        return {image.pixelColor(x, y).name() for x in range(image.width()) for y in range(image.height())}

    assert theme.SIGNAL_CURSOR in inks(0, COL_FILENAME)
    assert theme.highlight in inks(1, COL_FILENAME)
    assert theme.highlight not in inks(0, COL_DESCRIPTION)
    assert theme.colors.hover in inks(1, COL_DESCRIPTION)
    table.highlight_background = False
    assert theme.colors.hover not in inks(1, COL_DESCRIPTION)
    table.set_playing_path(items[2]["path"])
    assert theme.SIGNAL_CURSOR not in inks(2, COL_FILENAME)


def test_signal_menu_and_loop_keep_native_selection(window):  # noqa: F811
    window._settings.update(theme="signal", reduce_motion=True)
    window._apply_theme()
    menu = ShortcutMenu(window)
    menu_section(menu, "Output")
    action = menu.addAction(menu_icon("clip_add"), "Add clip\tCtrl+B")
    menu.addAction(menu_icon("search"), "Search by similarity\tShift+F")
    menu.show()
    menu.setActiveAction(action)
    rect = menu.actionGeometry(action)
    assert pixel(menu.grab().toImage(), rect.x() + 2, rect.center().y()) == theme.colors.ink
    assert menu.activeAction() is action and action.text().endswith("Ctrl+B")
    menu.hide()
    table = LoopTable()
    table.setParent(window)
    table.resize(440, 240)
    table.show()
    assert not table.viewport().grab().isNull()
    table.setRowCount(2)
    for i in range(2):
        item = QTableWidgetItem(f"{i + 1:02}")
        item.setCheckState(Qt.Checked if i else Qt.Unchecked)
        table.setItem(i, 0, item)
    table.setCurrentCell(1, 0)
    assert not table.viewport().grab().isNull()
    assert table.item(1, 0).checkState() == Qt.Checked
    assert table.currentRow() == 1
    table.hide()


def test_signal_reroll_only_scans_changed_unlocked_groups(window, monkeypatch):  # noqa: F811
    monkeypatch.setattr(motion, "system_reduces_motion", lambda: False)
    window._settings.update(theme="signal", reduce_motion=False)
    window._apply_theme()
    view = Arrangement()
    view.setParent(window)
    view.resize(670, 258)
    view.show()
    QApplication.processEvents()
    canvas = view.canvas
    empty = canvas.grab().toImage()
    assert pixel(empty, 2, 2) == theme.colors.background

    def group(label):
        layers = [layer(dict(label=label, path=f"source{i}.wav", rate=48000, start=0, end=24000, anchor=0,
                             frames=24000, channels=2, speed=1., reverse=False, gain=0.,
                             processing={"bands": [], "channel": 0}), None) for i in (1, 2)]
        return composition(layers)

    old = [group(str(i)) for i in range(3)]
    updated = [group("New"), *old[1:]]
    locked = frozenset({2})
    view.display(old, {}, False, Selection(), True, locked)
    canvas.finish_transition()
    cell = canvas.cell(0, 0)
    title = canvas.cell(0, 0)
    title.setHeight(canvas.fontMetrics().height() + 7)
    before = canvas.grab(title).toImage()
    view.set_time(.25)
    assert canvas.grab(title).toImage() == before
    playing = canvas.grab(cell).toImage()
    assert any(playing.pixelColor(x, playing.height() // 2).name() == theme.SIGNAL_CURSOR
               for x in range(playing.width()))
    view.set_time(None)
    stable = [canvas.grab(canvas.card(i)).toImage() for i in (1, 2)]
    view.display(updated, {}, False, Selection(), True, locked)
    assert canvas.scanning == {0}
    canvas.animation.setCurrentTime(70)
    assert [canvas.grab(canvas.card(i)).toImage() for i in (1, 2)] == stable
    window._settings["reduce_motion"] = True
    view.display(old, {}, False, Selection(), True, locked)
    assert not canvas.scanning and canvas.outgoing is None
    view.hide()


def test_signal_progress_segments_follow_reported_work(window):  # noqa: F811
    window._settings.update(theme="signal", reduce_motion=True)
    window._apply_theme()
    task = window.task
    owner = object()
    task.report(owner, "Scanning", 25, 100)
    QApplication.processEvents()
    bar = task.progress
    assert bar.isVisible() and bar.value() == 25
    image = bar.grab().toImage()
    y = bar.height() // 2
    assert pixel(image, 4, y) == theme.highlight
    assert pixel(image, 8, y) == theme.colors.surface
    x = (bar.width() // 16) * 8 + 3
    assert pixel(image, x, y) != theme.highlight
    task.report(owner, "Done", 100, 100)
    assert pixel(bar.grab().toImage(), x, y) == theme.highlight
    task.report(owner, "Searching")
    assert bar.isHidden()
    task.finish(owner)
