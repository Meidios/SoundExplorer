import errno
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from soundexplorer_ui.results import (
    COL_FILENAME,
    FileTable,
    FileTableModel,
    format_duration,
    format_time,
)


@pytest.fixture
def app_module(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[1] / "soundexplorer.py"
    spec = importlib.util.spec_from_file_location("frontend_app", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    application = QApplication.instance() or QApplication([])
    assert module.RUNTIME_PATHS.config.is_relative_to(tmp_path)
    monkeypatch.setattr(module, "_resolve_audio_device", lambda cfg: (None, ""))
    monkeypatch.setattr(module.MainWindow, "_resume_interrupted_work", lambda self: None)
    # Applying a workspace theme changes the shared QApplication font.
    original_font = application.font()
    yield module
    application.setFont(original_font)
    application.processEvents()


@pytest.fixture
def window(app_module):
    win = app_module.MainWindow()
    # Ordinary UI tests skip automatic driver discovery. The first-paint
    # tests below create their own window with a simulated GPU worker.
    win._work._cancel_first_paint()
    win.show()
    QApplication.processEvents()
    yield win
    win.close()
    QApplication.processEvents()


@pytest.fixture
def preview_output(app_module, monkeypatch):
    monkeypatch.setattr(app_module.sd, "OutputStream", MagicMock())
    monkeypatch.setattr(
        app_module.sd, "query_devices", lambda *args, **kwargs: dict(max_output_channels=2, default_samplerate=48000)
    )


@contextmanager
def persisted_library(window):
    from soundexplorer_core.storage import AudioDatabase

    db = AudioDatabase(window.db.path, worker=True)
    try:
        yield db
    finally:
        db.conn.close()


def rows(n):
    return [{"path": f"C:/SFX/Test_{i:06}.wav", "name": f"Test_{i:06}.wav"} for i in range(n)]


def test_title_view_switch_and_reduced_motion(window, monkeypatch):
    from soundexplorer_ui import motion

    monkeypatch.setattr(motion, "system_reduces_motion", lambda: False)
    window._settings["reduce_motion"] = False
    switch = window.viewSwitch
    assert switch.parentWidget() is window.titleBar
    for width in (680, 480, 1280):
        window.resize(width, 720)
        QApplication.processEvents()
        assert abs(switch.geometry().center().x() - window.rect().center().x()) <= 1
        assert window.bList.width() == window.bSpace.width()
        top = switch.geometry().top()
        bottom = window.hSplit.y() + window.hSplit.contentsMargins().top() - switch.geometry().bottom() - 1
        assert abs(top - bottom) <= 2
    window.bSpace.click()
    assert window.space.isVisible() and not window.tbl.isVisible()
    switch._slide.setCurrentTime(40)
    progress = switch._progress
    assert 0 < progress < 1
    window.bList.click()
    assert switch._progress == progress and window.tbl.isVisible()
    until(lambda: switch._progress == 0)
    window._settings["reduce_motion"] = True
    window.bSpace.click()
    assert switch._progress == 1 and window.space.isVisible()


def test_inspector_and_folder_motion(window, monkeypatch):
    from soundexplorer_ui import motion

    monkeypatch.setattr(motion, "system_reduces_motion", lambda: False)
    window.resize(1440, 860)
    window._settings.update(reduce_motion=False)
    window._apply_theme()
    QApplication.processEvents()
    browser = window.ucsBrowser
    assert window.folderTree.isAnimated()
    browser.tabs.setCurrentIndex(2)
    assert browser.pages.currentWidget() is window.clips and browser.pages.graphicsEffect()
    browser.tabs._slide.setCurrentTime(40)
    position = browser.tabs._progress
    assert 0 < position < 2
    browser.tabs.setCurrentIndex(0)
    assert browser.tabs._progress == position and window.infoPanel.scroll.isVisible()
    until(lambda: browser.tabs._progress == 0 and browser.pages.graphicsEffect() is None)
    window._settings.update(reduce_motion=True)
    window._apply_theme()
    browser.tabs.setCurrentIndex(1)
    assert browser.tabs._progress == 1 and browser.pages.currentWidget() is browser
    assert browser.pages.graphicsEffect() is None and not window.folderTree.isAnimated()


def test_vertical_speed_drag_and_reset(window):
    from PySide6.QtCore import QPoint

    dial = window.spdSld
    center = dial.rect().center()
    assert dial._position() == 0
    QTest.mousePress(dial, Qt.LeftButton, pos=center)
    QTest.mouseMove(dial, center + QPoint(12, 0))
    assert dial.value() == 100
    QTest.mouseMove(dial, center - QPoint(0, 80))
    assert dial.value() == 200 and dial._position() == 0.5
    QTest.mouseMove(dial, center - QPoint(0, 170))
    assert window.player.speed == 4 and dial._position() == 1
    QTest.mouseRelease(dial, Qt.LeftButton, pos=center + QPoint(0, 170))
    assert window.player.speed == 0.01 and dial._position() == -1
    QTest.mouseClick(dial, Qt.LeftButton, pos=center)
    assert window.player.speed == 1 and dial.value() == 100
    dial.setValue(75)
    QTest.mouseDClick(dial, Qt.LeftButton, pos=QPoint(4, 14))
    assert window.player.speed == 1 and dial.value() == 100


def test_reference_clear_corner_and_tab_close_target(window):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QTabBar

    for slot, button in window.reference_buttons.items():
        button.capture("test.wav")
        clear = button.clear_button
        assert button.text() == slot and clear.isVisible()
        assert button.childAt(button.width() - 6, 6) is clear
        assert button.childAt(QPoint(button.width() - 6, button.height() - 6)) is None
        assert button.childAt(button.rect().center()) is None
        clear.click()
        assert button.reference is None
    window._add_tab("Footsteps")
    close = window.tabBar.tabButton(1, QTabBar.RightSide)
    assert close.iconSize().width() == 14 and close.width() == 22
    close.click()
    assert window.tabBar.count() == 1


def test_graphite_defaults_and_settings_controls(window, app_module, monkeypatch):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QStyle

    assert window._settings["theme"] == "graphite" and window._settings["auto_play"]
    assert app_module.save_config(dict(window._settings, theme="dark", auto_play=False))
    saved = app_module.load_config()
    assert saved["theme"] == "dark" and not saved["auto_play"]
    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    dialog = app_module.SettingsDialog(window._settings, window, paths=app_module.RUNTIME_PATHS)
    dialog.nav.setCurrentItem(dialog.nav.findItems("Appearance", Qt.MatchExactly)[0])
    dialog.show()
    QApplication.processEvents()
    for combo in (dialog.cbTheme, window.clips.groups):
        assert not combo.style().styleHint(QStyle.SH_ComboBox_Popup, None, combo)
    spin = dialog.sbSize
    value = spin.value()
    QTest.mouseClick(spin, Qt.LeftButton, pos=QPoint(spin.width() - 9, 6))
    assert spin.value() == value + 1
    QTest.mouseClick(spin, Qt.LeftButton, pos=QPoint(spin.width() - 9, spin.height() - 6))
    assert spin.value() == value
    dialog.reject()


def test_transport_width_and_time(window):
    window.resize(1280, 720)
    QApplication.processEvents()
    old_min = window.minimumSizeHint().width()
    window.lInfo.setText("a" * 95 + ".wav  ·  96000 Hz  ·  Stereo  ·  00:05.2")
    for _ in range(4):
        QApplication.processEvents()
    assert window.minimumSizeHint().width() == old_min
    assert window.width() <= 1280
    assert window.lInfo.toolTip().startswith("a" * 95)
    assert [format_duration(x) for x in (0.08, 0.92, 1.023, 60)] == ["80 ms", "920 ms", "1.023 s", "01:00"]
    assert format_time(59.99) == "01:00.0"


def test_multi_selection_refresh_and_sort(app_module):
    table = FileTable()
    table.setHorizontalHeaderLabels(app_module.MainWindow.COLS)
    data = rows(1500)
    table.set_rows(data)
    table.model().expose(1000)
    sm = table.selectionModel()
    for row in [1, 4, 650]:
        idx = table.model().index(row, COL_FILENAME)
        sm.select(idx, QItemSelectionModel.Rows | QItemSelectionModel.Select)
    sm.setCurrentIndex(idx, QItemSelectionModel.NoUpdate)
    changes = []
    table.itemSelectionChanged.connect(lambda: changes.append(True))
    table.set_rows(data[::-1])
    assert not changes
    selected = {data[i]["path"] for i in [1, 4, 650]}
    assert set(table.get_selected_paths()) == selected
    assert table.snapshot().current == data[650]["path"]
    table.model().sort(COL_FILENAME, Qt.AscendingOrder)
    assert set(table.get_selected_paths()) == selected
    assert table.snapshot().current == data[650]["path"]
    table.set_rows(data[:10])
    assert len(table.get_selected_paths()) == 2


def test_update_cost_independent_of_library_size(app_module, monkeypatch):
    from soundexplorer_ui import results

    data = rows(100_000)
    model = FileTableModel(app_module.MainWindow.COLS)
    model.set_rows(data)
    assert model.rowCount() == 500
    normalize = MagicMock(wraps=results.normalize_path)
    with monkeypatch.context() as patch:
        patch.setattr(results, "normalize_path", normalize)
        assert model.update_rows([(row["path"], row) for row in data[-10:]]) == 10
        assert normalize.call_count == 10
    model.sort(COL_FILENAME, Qt.DescendingOrder)
    notifications = []
    model.dataChanged.connect(lambda a, b: notifications.append((a.row(), b.row())))
    model.update_rows((row["path"], dict(row, duration=3)) for row in data[-10:])
    assert notifications == [(0, 9)]
    assert all(row["duration"] == 3 for row in model.rows[:10])


def test_tabs_follow_content_and_persist(window, app_module):
    w = window
    w._add_tab("Rifle", search_text="rifle")
    w._add_tab("Rain", search_text="rain")
    w.tabBar.moveTab(2, 1)
    assert (w.tabBar.tabText(1), w.inp.text()) == ("Rain", "rain")
    w.tabBar.setCurrentIndex(2)
    assert w.inp.text() == "rifle"
    w.inp.setText("rifle metal")
    w._on_tab_duplicate(2)
    assert w.inp.text() == "rifle metal"
    w._on_tab_close(1)
    assert w.inp.text() == "rifle metal"
    w._on_tab_lock_toggle(w.tabBar.currentIndex())
    w.inp.setText("rifle distant")
    w.close()
    other = app_module.MainWindow()
    try:
        other.tabBar.setCurrentIndex(1)
        assert other.inp.text() == "rifle distant"
        assert other._active_tab.locked
    finally:
        other.close()


def test_legacy_and_manual_layouts(window, app_module):
    w = window
    path = app_module.RUNTIME_PATHS.layout_file
    legacy = {"name": "F1", "show_info_panel": False, "hidden_columns": [4], "window_w": 1280}
    path.write_text(json.dumps({"slots": {"0": legacy}}))
    w._auto_load_layout()
    assert w.infoPanel.isHidden() and not w.bToggleInfo.isChecked()
    assert w.tbl.isColumnHidden(4)
    w.bToggleInfo.setChecked(True)
    assert not app_module.RUNTIME_PATHS.config_file.exists()
    hdr = w.tbl.horizontalHeader()
    hdr.moveSection(hdr.visualIndex(1), 0)
    hdr.resizeSection(1, 213)
    app_module.save_layout_slot(2, w._gather_layout())
    w._quick_load_layout(0)
    assert w.infoPanel.isHidden()
    w._quick_load_layout(2)
    assert not w.infoPanel.isHidden()
    assert hdr.logicalIndex(0) == 1 and hdr.sectionSize(1) == 213
    w.close()
    # Closing can finish on the next event loop tick when audio shutdown is still pending.
    until(lambda: w._lifecycle.closed)
    assert app_module.load_layout_slot(0) == legacy
    assert app_module.load_layout_slot()["show_info_panel"]


def wait_results(window, count):
    import time

    limit = time.monotonic() + 3
    expected = "1 file" if count == 1 else f"{count:,} files"
    while window.cnt.text() != expected and time.monotonic() < limit:
        QApplication.processEvents()
        time.sleep(0.005)
    assert window.cnt.text() == expected, window.searchNotice.label.toolTip()


def test_only_favorites(window):
    row = rows(1)[0]
    window.db.upsert(dict(row, size=1, fmt="WAV", dur=0.1, rate=48000, ch=1, bits=16))
    window._refresh()
    wait_results(window, 1)
    window._on_cell_clicked(0, 0)
    window.bOnlyMarked.setChecked(True)
    wait_results(window, 1)
    assert window.tbl.rowCount() == 1
    window._on_cell_clicked(0, 0)
    wait_results(window, 0)
    assert window.tbl.rowCount() == 0 and window.cnt.text() == "0 files"


def test_space_shortcut_and_text_entry(window):
    assert not window.spaceShortcut.autoRepeat()
    window.activateWindow()
    window.inp.setFocus()
    QApplication.processEvents()
    toggle = MagicMock()
    window.spaceShortcut._toggle = toggle
    QTest.keyClicks(window.inp, "metal hit")
    assert window.inp.text() == "metal hit"
    toggle.assert_not_called()
    window.bLoop.setFocus()
    QTest.keyClick(window.bLoop, Qt.Key_Space)
    toggle.assert_called_once()
    assert not window.bLoop.isChecked()


def test_output_reuses_only_matching_configuration(app_module, monkeypatch):
    sd = app_module.sd
    monkeypatch.setattr(sd, "query_devices", lambda *a, **kw: dict(default_samplerate=48000, max_output_channels=2))
    stream = MagicMock()
    monkeypatch.setattr(sd, "OutputStream", stream)
    player = app_module.Player()
    try:
        for device, size in [(1, 512), (1, 512), (2, 512), (2, 128)]:
            player.configure_output(device, size)
            assert player._ensure_stream()
        assert [(c.kwargs["device"], c.kwargs["blocksize"]) for c in stream.call_args_list] == [
            (1, 512),
            (2, 512),
            (2, 128),
        ]
        assert stream.return_value.close.call_count == 2
        errors = []
        player.status.connect(errors.append)
        player.set_device(3)
        stream.side_effect = RuntimeError("unavailable")
        assert not player._ensure_stream() and errors
    finally:
        player.close()


def until(predicate):
    import time

    deadline = time.monotonic() + 4
    while not predicate() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    assert predicate()


def sample(path, duration=0.08):
    return dict(
        path=str(path),
        name=path.name,
        fmt="WAV",
        dur=duration,
        size=512,
        rate=48000,
        ch=1,
        bits=16,
        waveform="[[0.2,-0.1],[0.5,-0.7]]",
        loudness_rms=-17,
        loudness_peak=-2,
        brightness=20,
        harmonicity=50,
        noisiness=60,
        descr=path.stem,
    )


def mapped_sound(path, i):
    from soundexplorer_core.analysis import ANALYSIS_VERSION
    from soundexplorer_core.storage import METADATA_VERSION

    return dict(
        sample(path), metadata_version=METADATA_VERSION, analysis_version=ANALYSIS_VERSION,
        analysis_state="ready", brightness=10 + i % 70, integrated_lufs=-20, crest_factor=14,
        spectral_rolloff=3000 + i % 97 * 50, transient_density=i % 7, log_duration=0.2,
        cat="IMPACTS", subcat="METAL" if i % 2 else "GLASS",
    )


def test_space_narrow_strip_tracks_all_neighbors_and_preserves_reference(window, tmp_path, monkeypatch):
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QWheelEvent

    wait_results(window, 0)
    monkeypatch.setattr(window._audition, "request", MagicMock())
    window.db.upsert_many(mapped_sound(tmp_path / f"Hit_{index:02}.wav", index) for index in range(29))
    window._refresh()
    wait_results(window, 29)
    window.bSpace.click()
    space = window.space
    space.setFixedSize(640, 154)
    until(lambda: space.layer is not None and space.count == 29)
    space.choose(0)
    until(lambda: len(space.neighbors) == 13)
    neighbors = list(space.neighbors)

    def cards():
        space.repaint()
        return [(rect.center().toPoint(), value) for rect, action, value, _ in space.controls if action == "compare"]

    def wheel(angle, pixels=QPoint()):
        point = QPointF(cards()[1][0])
        event = QWheelEvent(point, space.mapToGlobal(point), pixels, angle, Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        QApplication.sendEvent(space, event)
        assert event.isAccepted()

    assert len(cards()) < 13
    original_zoom = space.zoom
    wheel(QPoint(0, -120))
    assert space.current == neighbors[1]
    wheel(QPoint(-120, 0))
    assert space.current == neighbors[2]
    wheel(QPoint(), QPoint(40, 0))
    assert space.current == neighbors[1] and space.zoom == original_zoom
    for candidate in neighbors[2:]:
        QTest.keyClick(space, Qt.Key_Right)
        visible = [value for _, value in cards()]
        assert visible[0] == space.reference == neighbors[0]
        assert candidate == space.current and candidate in visible
    QTest.keyClick(space, Qt.Key_Down)
    assert space.current == neighbors[0] and space.strip_offset == 0
    QTest.keyClick(space, Qt.Key_Left)
    assert space.current == neighbors[-1] and space.strip_offset > 0
    controls = cards()
    QTest.mousePress(space, Qt.LeftButton, pos=controls[1][0])
    QTest.mouseMove(space, controls[2][0])
    QTest.mouseRelease(space, Qt.LeftButton, pos=controls[3][0])
    assert space.current == controls[3][1] and space.reference == neighbors[0]
    space.setFixedWidth(1250)
    until(lambda: space.strip_offset == 0)
    assert [value for _, value in cards()] == neighbors


def test_space_sweep_compare_filter_and_restore(window, tmp_path, preview_output):
    import numpy as np
    import soundfile as sf
    from PySide6.QtCore import QPointF

    wait_results(window, 0)
    window._settings["auto_play"] = False
    paths = [tmp_path / f"Hit_{i}.wav" for i in range(12)]
    for path in paths:
        sf.write(path, np.zeros(3840), 48000)
    window.db.upsert_many([mapped_sound(path, i) for i, path in enumerate(paths)])
    window._refresh()
    wait_results(window, 12)
    window.bSpace.click()
    space = window.space
    until(lambda: space.layer is not None)
    index = space.index
    assert space.count == 12 and window.tbl.isHidden()
    points = [QPointF(*xy).toPoint() for xy in space.xy]
    first, middle, last = points[:3]
    QTest.mousePress(space, Qt.LeftButton, Qt.NoModifier, first)
    QTest.mouseMove(space, middle)
    QTest.mouseRelease(space, Qt.LeftButton, Qt.NoModifier, last)
    until(lambda: window.infoPanel.path == str(paths[2]) and len(space.neighbors) == 12)
    assert window._loaded_fp == str(paths[2]) and not window.player.playing
    assert window.tbl.get_selected_paths() == [str(paths[2])]
    assert space.current == space.reference == space.neighbors[0] == 2
    QTest.keyClick(space, Qt.Key_Down)
    assert space.current == space.neighbors[1] and space.reference == 2
    QTest.keyClick(space, Qt.Key_Up)
    until(lambda: window.infoPanel.path == str(paths[2]))
    assert space.current == 2
    QTest.mouseClick(space, Qt.LeftButton, Qt.NoModifier, space.controls[0][0].center().toPoint())
    until(lambda: space.layer is not None)
    assert space.using_ucs and index.ucs_names == ("Glass", "Metal")
    QTest.mouseClick(space, Qt.LeftButton, Qt.NoModifier, space.controls[1][0].center().toPoint())
    until(lambda: space.layer is not None and len(space.neighbors) == 6)
    assert space.count == 6 and all(i % 2 == 0 for i in space.neighbors)
    QTest.keyClick(space, Qt.Key_Escape)
    assert space.count == 12
    layout = window._gather_layout()
    window.bList.click()
    assert window.tbl.isVisible() and window.tbl.get_selected_paths() == [str(paths[2])]
    window._apply_layout(layout)
    until(lambda: space.layer is not None)
    assert space.index is index and space.current == 2 and space.using_ucs
    window.inp.setText("Hit_2")
    window._refresh()
    wait_results(window, 1)
    until(lambda: space.layer is not None and space.count == 1)
    assert space.index is index and list(space.targets) == [2]
    window.inp.setText("absentsound")
    window._refresh()
    wait_results(window, 0)
    until(lambda: space.layer is not None and not len(space.targets))
    assert window.searchNotice.isVisible()
    window.bList.click()
    assert window.searchNotice.isVisible() and window.searchNotice.parentWidget() is window.tbl.viewport()


def test_space_keeps_rendered_dots_without_old_hits_during_folder_changes(window, tmp_path):
    from PySide6.QtCore import QPointF

    wait_results(window, 0)
    folders = [tmp_path / name for name in ("A", "B", "C")]
    window.db.upsert_many([mapped_sound(folder / f"Hit{i}.wav", i) for i, folder in enumerate(folders)])
    window._refresh()
    wait_results(window, 3)
    window.bSpace.click()
    space = window.space
    until(lambda: space.layer is not None)
    old_layer, old_index, old_token = space.layer, space.index, space.controller.filter
    center = QPointF(*space.xy[0])
    original = space.grab().toImage()
    window._folder_filter = str(folders[1])
    window._refresh()
    assert old_token.is_set() and space.index is None and space._backdrop is old_layer
    assert space.hit(center)[0] != "pick"
    space.choose(0)
    assert not window.tbl.get_selected_paths()
    during = space.grab().toImage()
    assert during.pixelColor(center.toPoint()) == original.pixelColor(center.toPoint())
    window._folder_filter = str(folders[2])
    window._refresh()
    assert space._backdrop is old_layer
    space.accept_map(old_token, old_index, None)
    assert space.index is None
    wait_results(window, 1)
    until(lambda: space.layer is not None and space.count == 1)
    assert space._backdrop is None and space.row(space.targets[0])["name"] == "Hit2.wav"
    window._folder_filter = str(tmp_path / "empty")
    window._refresh()
    wait_results(window, 0)
    until(lambda: space._backdrop is None and not space.count)
    assert window.searchNotice.isVisible()
    window._folder_filter = str(folders[0])
    window._refresh()
    window._results.failed(window._search.generation, "offline")
    assert space._backdrop is None and space.index is None


def test_space_refresh_analysis_and_cancel_previous_scope(window, tmp_path):
    wait_results(window, 0)
    path = tmp_path / "first.wav"
    window.db.upsert(sample(path))
    window._refresh()
    wait_results(window, 1)
    window.bSpace.click()
    space = window.space
    until(lambda: space.message.startswith("No analyzed"))
    window.db.upsert(mapped_sound(path, 0))
    space.changed()
    until(lambda: space.layer is not None)
    assert space.count == 1 and space.index.coords.tolist() == [[0.5, 0.5]]
    first = space.index
    window.db.upsert(mapped_sound(path, 1))
    space.refresh_analysis()
    assert space.index is first
    space.drag = "sweep"
    until(lambda: space.deferred_map is not None)
    assert space.index is first
    QTest.mouseRelease(space, Qt.LeftButton)
    until(lambda: space.layer is not None and space.index is not first)
    assert space.index.ucs_names == ("Metal",)
    old_filter, old_index, old_positions = space.controller.filter, space.index, space.positions
    other = window.dbmgr.create("Other")
    other.upsert(mapped_sound(tmp_path / "second.wav", 2))
    other.conn.close()
    assert window._switch_lib("Other")
    until(lambda: space.layer is not None and space.row(0)["name"] == "second.wav")
    assert old_filter.is_set()
    space.accept_map(old_filter, old_index, old_positions)
    assert space.index is not old_index and space.index.ucs_names == ("Glass",)


def test_space_candidate_scope_and_duplicate_paths(window, tmp_path):
    from threading import Event

    import numpy as np

    from soundexplorer_services.space import build_index

    other = window.dbmgr.create("Archive")
    items = [mapped_sound(tmp_path / f"Hit_{i}.wav", i) for i in range(4)]
    window.db.upsert_many(items[:2])
    other.upsert_many(items[1:])
    other.conn.close()
    databases = (window.db.path, other.path)
    index = build_index(databases, Event())
    assert len(index.keys) == 4
    assert index.nearest(0, np.array([True, True, False, True]), {}, Event()) == [0, 1, 3]
    limited = build_index(databases, Event(), {other.path: [items[-1]["path"]]})
    assert len(limited.keys) == 1 and limited.features[0, 0] == items[-1]["brightness"]


def test_space_dense_zoom_at_viewport_edges(window, tmp_path):
    import numpy as np

    wait_results(window, 0)
    window.db.upsert_many([mapped_sound(tmp_path / f"Hit_{i}.wav", i) for i in range(2400)])
    window._refresh()
    wait_results(window, 2400)
    window.bSpace.click()
    space = window.space
    until(lambda: space.layer is not None)
    space.setFixedHeight(184)
    QApplication.processEvents()
    space.index.coords[:] = np.random.default_rng(0).uniform(0.35, 0.65, (2400, 2))
    space.index.coords[0] = [0.5, 0.5 + (0.5 - 0.001) / (2 * 0.82)]
    space.zoom_at(space.center, 2)
    for bottom in (space.height() - space._footer_height(), space.height()):
        space.area.setBottom(bottom)
        space.draw_map()
        assert bottom - 1 < space.xy[0, 1] < bottom and len(space.targets) == 2400


def test_search_sort_history_and_thumbnails(window, tmp_path, app_module):
    window.db.upsert_many([sample(tmp_path / "metal.wav"), sample(tmp_path / "rain.wav", 0.26)])
    window.inp.setText("metal")
    window._refresh()
    old = window._search.generation
    window.inp.setText("rain")
    window._on_search_committed("rain")
    wait_results(window, 1)
    window._search_ready(old, None)
    model = window.tbl.model()
    assert model.rows[0]["name"] == "rain.wav"
    assert window.search_history.recent(1)[0][0] == "rain"
    assert "waveform_data" not in model.rows[0].keys()
    index = model.index(0, app_module.COL_WAVEFORM)
    until(lambda: bool(index.data(Qt.UserRole)))
    packed = model.thumbnail(model.rows[0], packed=True)
    assert not packed.flags.writeable and packed.shape == (2, 2)
    assert model.thumbnail(model.rows[0], packed=True) is packed
    index.data(Qt.UserRole)[0][0] = 1
    assert index.data(Qt.UserRole)[0] == [0.2, -0.1]
    window.inp.clear()
    window.tbl.horizontalHeader().setSortIndicator(app_module.COL_DURATION, Qt.DescendingOrder)
    wait_results(window, 2)
    assert [r["duration"] for r in model.rows] == [0.26, 0.08]
    window._search_by_similarity(str(tmp_path / "metal.wav"))
    wait_results(window, 2)
    assert window.similarity.isVisible() and window.similarity.label.toolTip().endswith("metal.wav")
    assert not window.tbl.horizontalHeader().isSortIndicatorShown()
    assert model.rows[0]["name"] == "metal.wav"
    window.similarity.action.click()
    wait_results(window, 2)
    assert window.similarity.isHidden() and window.tbl.horizontalHeader().isSortIndicatorShown()
    assert model.rows[0]["name"] == "rain.wav"


def test_all_database_similarity_ignores_local_filters_and_restores_scope(window, tmp_path):
    from soundexplorer_core.analysis import ANALYSIS_VERSION
    from soundexplorer_ui.tabs import TabState

    wait_results(window, 0)
    other = window.dbmgr.create("Other")
    third = window.dbmgr.create("Third")

    def sound(name, brightness):
        return dict(sample(tmp_path / name), brightness=brightness, integrated_lufs=-20, crest_factor=14,
                    spectral_rolloff=9500, transient_density=1, log_duration=1.2,
                    analysis_version=ANALYSIS_VERSION, analysis_state="ready")

    target = sound("target.wav", 40)
    window.db.upsert_many([target, sound("far.wav", 80)])
    other.upsert_many([target, sound("near.wav", 42)])
    third.upsert(sound("middle.wav", 55))
    other.conn.close()
    third.conn.close()
    window.inp.setText("target")
    window._refresh()
    wait_results(window, 1)
    window.tbl.setCurrentCell(0, COL_FILENAME)
    window._similarity_all()
    wait_results(window, 4)
    model = window.tbl.model()
    assert [row["name"] for row in model.rows] == ["target.wav", "near.wav", "middle.wav", "far.wav"]
    assert model.source_for(str(tmp_path / "near.wav")) == other.path
    tooltip = model.index(1, COL_FILENAME).data(Qt.ToolTipRole)
    assert "Other" in tooltip and "Distance" in tooltip and str(tmp_path) not in tooltip
    assert window.tbl.get_selected_paths() == [target["path"]]
    restored = TabState.restore(json.loads(json.dumps(window._active_tab.serialize())))
    assert restored.reference == target["path"] and restored.library_scope == ()
    window.tabBar.setCurrentIndex(0)
    wait_results(window, 1)
    assert window.inp.text() == "target"
    window.tabBar.setCurrentIndex(1)
    wait_results(window, 4)
    assert window._results.reference == target["path"]
    window.similarity.action.click()
    wait_results(window, 4)
    assert [row["name"] for row in model.rows] == ["far.wav", "middle.wav", "near.wav", "target.wav"]
    window._set_scope(("Other", "Third"))
    wait_results(window, 3)
    window._set_scope(None)
    wait_results(window, 2)
    window._search_by_similarity(target["path"])
    wait_results(window, 2)
    assert [row["name"] for row in model.rows] == ["target.wav", "far.wav"]


def test_similarity_across_stale_duplicate_and_offline_databases(window, tmp_path):
    from threading import Event

    from soundexplorer_core.analysis import (
        ANALYSIS_VERSION,
        feature_vector_from_mapping,
        robust_statistics,
        similarity_distance,
    )
    from soundexplorer_core.storage import normalize_path
    from soundexplorer_services.search import SearchRequest, run_search

    wait_results(window, 0)
    other = window.dbmgr.create("Production")
    offline = str(tmp_path / "offline.db")
    reference = str(tmp_path / "ref.wav")
    data = dict(sample(tmp_path / "ref.wav"), analysis_version=ANALYSIS_VERSION, integrated_lufs=-19,
                zero_crossing_rate=0.5, log_duration=0.35, spectral_rolloff=4400)
    window.db.upsert(dict(data, analysis_version=0, brightness=-1))
    other.upsert(data)
    for i in range(20):
        window.db.upsert(dict(data, path=str(tmp_path / f"file{i}.wav"), analysis_version=3,
                              rate=96000, brightness=10+i, integrated_lufs=-20+i/4))
    other.conn.close()
    result = run_search(SearchRequest((window.db.path, offline, other.path), reference=reference), Event())
    assert result.unavailable == (offline,)
    assert result.sources[normalize_path(reference)] == other.path
    assert len(result.rows) == 21 and result.rows[0]["path"] == reference
    assert result.rows[result.positions[normalize_path(tmp_path / "file0.wav")]]["brightness"] == 20
    vectors = [feature_vector_from_mapping(row) for row in result.rows]
    stats = robust_statistics(vectors)
    expected = [similarity_distance(vectors[0], vector, stats) for vector in vectors]
    assert [row["distance"] for row in result.rows] == pytest.approx(sorted(expected))


def test_management_smart_collection_and_bin_drag(window, tmp_path, monkeypatch):
    from unittest.mock import Mock

    import numpy as np
    import soundfile as sf

    from soundexplorer_core.studio import recording
    from soundexplorer_ui import spotting
    from soundexplorer_ui.dialogs import MetadataEditorDialog
    from soundexplorer_ui.management import Maintenance, SmartCollections
    from soundexplorer_ui.metadata_tools import BatchMetadata

    wait_results(window, 0)
    path = tmp_path / "door.wav"
    sf.write(path, np.linspace(-0.2, 0.2, 4800), 48000)
    window.db.upsert(sample(path, 0.1))
    window.studio.record("Export", path, "Menu")
    window.studio.annotate([path], 5, "Blue", "metal", False)
    manager = Maintenance(window)
    assert len(manager.rows) == 1
    manager.search.setText("Menu")
    assert not manager.table.isRowHidden(0)
    manager.check()
    assert not manager.rows
    manager.toggle(True)
    assert window._work.watching()
    manager.toggle(False)
    assert not window._work.watching()
    manager.close()
    smart = SmartCollections(window)
    smart.query.setText("personal:metal rating:>=4")
    smart.name.setText("Metal hits")
    smart.save()
    smart.open_query()
    wait_results(window, 1)
    assert window._active_tab.label == "Metal hits"
    editor = MetadataEditorDialog([str(path)], window.db, window)
    batch = BatchMetadata(editor)
    batch.pattern.setText("wood, impact")
    batch.plan(False)
    assert batch.preview.rowCount() == 1 and batch.write.isEnabled()
    batch.apply()
    assert window.db.get_by_path(str(path))["metadata_json"]
    editor.close()
    take = dict(recording(path), start=10, end=510, anchor=10, speed=0.5, reverse=True)
    window.studio.save([take], "Spotting Bin")
    spotting.show_picks(window, "Spotting Bin")
    window.picks.table.selectRow(0)
    drag = Mock()
    drag.exec.return_value = Qt.CopyAction
    monkeypatch.setattr(spotting, "QDrag", lambda table: drag)
    window.picks.table.startDrag(Qt.CopyAction)
    urls = drag.setMimeData.call_args.args[0].urls()
    assert len(urls) == 1 and sf.info(urls[0].toLocalFile()).frames == 1000
    assert window.picks.rows[0]["status"] == "Transferred"


def test_multilingual_ranking_fields_and_facets(window, tmp_path):
    from soundexplorer_core.storage import AudioFilters
    from soundexplorer_ui.discovery import FacetDialog

    wait_results(window, 0)
    window.db.upsert_many([
        dict(sample(tmp_path / "metal impact" / "01.wav"), descr="cloth rustle"),
        dict(sample(tmp_path / "02.wav"), descr="金属撞击", rate=96000),
        dict(sample(tmp_path / "metal hit.wav"), rate=192000),
        dict(sample(tmp_path / "metal impact.wav"), rate=96000, category="METAL"),
    ])
    window._filters = AudioFilters(natural=True, relevance=True, synonyms=True)
    window.inp.setText("金属撞击")
    window._refresh()
    wait_results(window, 4)
    rows = window.tbl.model().rows
    assert rows[0]["name"] == "metal impact.wav"
    assert rows[-1]["name"] == "01.wav"
    window.inp.setText('金属撞击 dur:<100ms sr:>=96k -path:"metal impact" channels:mono')
    window._refresh()
    wait_results(window, 2)
    facets = FacetDialog(window)
    window._search.request_counts(facets.token)
    until(lambda: bool(facets.counts))
    assert dict(facets.counts["sr"]) == {"96000": 1, "192000": 1}
    facets.deleteLater()
    window._filters = AudioFilters(synonyms=True, lexicon=("punch, hit",))
    window.inp.setText("punch")
    window._refresh()
    wait_results(window, 1)
    assert window.tbl.model().rows[0]["name"] == "metal hit.wav"


def test_selection_and_external_similarity_use_audio_and_weights(window, tmp_path):
    from threading import Event

    import numpy as np
    import soundfile as sf

    from soundexplorer_core.analysis import FEATURE_WEIGHTS, compute_features
    from soundexplorer_services.search import SearchRequest, run_search

    wait_results(window, 0)
    rate = 48000
    reference = tmp_path / "recording.wav"
    tones = [np.sin(2 * np.pi * hz * np.arange(rate) / rate).astype("float32") for hz in (400, 8000)]
    sf.write(reference, np.concatenate(tones), rate, subtype="FLOAT")
    window.db.upsert(dict(sample(reference), spectral_rolloff=5000, spectral_flatness=0.1))
    for label, signal in zip(("low.wav", "high.wav"), tones):
        vector = compute_features(signal, rate)
        window.db.upsert(dict(sample(tmp_path / label), brightness=vector.brightness,
                              spectral_rolloff=vector.spectral_rolloff, spectral_flatness=vector.spectral_flatness))
    weights = {k: float(k == "brightness") for k in FEATURE_WEIGHTS}
    for i, name in enumerate(("low.wav", "high.wav")):
        request = SearchRequest((window.db.path,), reference=str(reference), weights=weights,
                                reference_bounds=(i * rate, (i + 1) * rate))
        result = run_search(request, Event())
        assert [r["name"] for r in result.rows[:2]] == [reference.name, name]
    external = tmp_path / "external.wav"
    sf.write(external, tones[0], rate, subtype="FLOAT")
    window._settings["similarity_weights"] = weights
    window._search_by_similarity(str(external), all_databases=True, external=True)
    wait_results(window, 3)
    assert window.tbl.model().rows[0]["name"] == "low.wav"
    assert window.tbl.model().source_for(str(external)) is None


def test_cross_library_search_and_locked_tab(window, app_module, tmp_path):
    other = window.dbmgr.create("other")
    paths = [tmp_path / "metal one.wav", tmp_path / "metal two.wav"]
    window.db.upsert(sample(paths[0]))
    other.upsert_many([sample(path) for path in paths])
    window.coldb.create_collection("mixed")
    cid = window.coldb.list_collections()[0][0]
    window.coldb.add_to_collection(cid, [str(path) for path in paths])
    window._add_tab("mixed", collection_id=cid, search_text="metal")
    wait_results(window, 2)
    assert window.tbl.model().source_for(str(paths[1])) == other.path
    window.tbl.blockSignals(True)
    window.tbl.setCurrentCell(1, COL_FILENAME)
    window.tbl.blockSignals(False)
    window._on_tab_lock_toggle(1)
    window.close()
    restored = app_module.MainWindow()
    try:
        restored.tabBar.setCurrentIndex(1)
        wait_results(restored, 2)
        assert restored.tbl.get_selected_paths() == [str(paths[1])]
        assert restored._collection_filter == cid
    finally:
        restored.close()


def test_preview_delivery_prioritizes_current_intent_on_gui_thread(app_module):
    from PySide6.QtCore import QEvent, QObject, QThread

    from soundexplorer_services.preview import PreviewController

    events = []

    class OrdinaryWork(QObject):
        def customEvent(self, event):
            events.append("ordinary")

    receiver = OrdinaryWork()
    controller = PreviewController(None, None, None)
    thread = QThread.currentThread()
    controller.ready.connect(lambda token, value: events.append((token, value, QThread.currentThread())))
    try:
        QApplication.postEvent(receiver, QEvent(QEvent.User))
        controller._pool.submit(controller._post_ready, 0, "stale").result(3)
        controller.invalidate()
        controller._pool.submit(controller._post_ready, 1, "current").result(3)
        assert not events
        QApplication.processEvents()
        assert events == [(1, "current", thread), "ordinary"]
        controller._pool.submit(controller._post_ready, 1, "closing").result(3)
    finally:
        controller.close()
    QApplication.processEvents()
    assert events == [(1, "current", thread), "ordinary"]


def test_preview_skips_stale_results_and_reads_once(window, tmp_path, app_module, monkeypatch):
    from threading import Event

    import numpy as np
    import soundfile as sf

    from soundexplorer_services import preview

    paths = [tmp_path / "a.wav", tmp_path / "b.wav"]
    for path in paths:
        sf.write(path, np.zeros(4800, dtype=np.float32), 48000)
    window.db.upsert_many([sample(path) for path in paths])
    window._refresh()
    wait_results(window, 2)
    window._settings["auto_play"] = False
    monkeypatch.setattr(app_module.sd, "OutputStream", MagicMock())
    monkeypatch.setattr(
        app_module.sd, "query_devices", lambda *a, **kw: dict(max_output_channels=2, default_samplerate=48000)
    )
    original = sf.info
    gate, started = Event(), Event()

    def delayed(path):
        if str(path) == str(paths[0]):
            started.set()
            gate.wait(3)
        return original(path)

    monkeypatch.setattr(preview.sf, "info", delayed)
    monkeypatch.setattr(window, "_start_fast_waveform", lambda fp: None)
    monkeypatch.setattr(window, "_start_wf_analysis", lambda fp: None)
    try:
        window.tbl.setCurrentCell(0, 1)
        until(started.is_set)
        window.tbl.setCurrentCell(1, 1)
        until(lambda: window._loaded_fp == str(paths[1]))
        until(lambda: window.infoPanel._layout.count() > 4)
    finally:
        gate.set()
    QTest.qWait(50)
    assert window.wav._src_path == str(paths[1])
    assert not window.player.playing
    assert window._prepared.info.frames == 4800
    assert window._prepared.path == str(paths[1])


def test_settings_and_layout_dialog_imports(window, app_module, monkeypatch):
    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    dialog = app_module.SettingsDialog(window._settings, window, paths=app_module.RUNTIME_PATHS)
    assert dialog.leDB.placeholderText() == str(app_module.RUNTIME_PATHS.data)
    picker = app_module.LayoutSlotDialog("save", window, store=app_module.preferences)
    assert picker.lst.count() == 9
    assert not window.grab().isNull()


def test_incremental_updates_keep_selection_without_reset(window, tmp_path):
    a, b = tmp_path / "metal_a.wav", tmp_path / "metal_b.wav"
    window.db.upsert(sample(a))
    window._refresh()
    wait_results(window, 1)
    window.tbl.blockSignals(True)
    window.tbl.setCurrentCell(0, 1)
    window.tbl.blockSignals(False)
    resets = []
    window.tbl.model().modelReset.connect(lambda: resets.append(True))
    window.db.upsert_many([sample(a, 0.5), sample(b)])
    window._search.refresh_paths([str(a), str(b)])
    wait_results(window, 2)
    assert window.tbl.model().rows[0]["duration"] == 0.5
    assert window.tbl.get_selected_paths() == [str(a)]
    assert not resets
    window.db.upsert(sample(b, 0.75))
    window._queue_analysis_row_refresh(str(b))
    window._refresh_after_analysis()
    until(lambda: window.tbl.model().rows[1]["duration"] == 0.75)
    assert not resets


def test_unreadable_preferences_are_preserved(app_module):
    store = app_module.preferences
    app_module.RUNTIME_PATHS.ensure_writable_directories()
    for path in [store.paths.config_file, store.paths.layout_file]:
        path.write_text("{invalid", encoding="utf8")
    settings = store.load_config()
    assert not store.save_config(settings)
    assert not store.save_layout(None, {"name": "Auto-save"})
    assert store.paths.config_file.read_text() == "{invalid"
    assert store.paths.layout_file.read_text() == "{invalid"


@pytest.mark.parametrize("case", ["denied", "offline", "config", "location", "tabs", "corrupt", "migration", "future"])
def test_startup_storage_failures_are_safe_and_actionable(app_module, tmp_path, monkeypatch, case):
    import sqlite3
    from contextlib import closing

    from soundexplorer_core.storage import SCHEMA_VERSION

    paths = app_module.RUNTIME_PATHS
    paths.ensure_writable_directories()
    secret = "confidential-session"
    expects = {
        "denied": "permissions",
        "offline": "Reconnect",
        "config": "soundexplorer_config.json",
        "location": "soundexplorer_config.json",
        "tabs": "soundexplorer_config.json",
        "corrupt": "backup",
        "migration": "migration",
        "future": "newer",
    }
    if case == "denied":

        def denied(self):
            raise PermissionError(secret)

        monkeypatch.setattr(type(paths), "ensure_writable_directories", denied)
    elif case == "offline":
        paths.config_file.write_text(json.dumps({"db_dir": str(tmp_path / secret)}), encoding="utf-8")
    elif case in ("config", "location", "tabs"):
        text = {
            "config": '{"db_dir":',
            "location": json.dumps({"db_dir": [secret]}),
            "tabs": json.dumps({"locked_tabs": [{"label": [secret]}]}),
        }[case]
        paths.config_file.write_text(text, encoding="utf-8")
    elif case == "corrupt":
        (paths.data / "meta.db").write_bytes(b"not a database")
    elif case == "migration":
        (paths.legacy / "data").mkdir(parents=True)
        (paths.legacy / "data" / f"{secret}.db").write_bytes(b"bad sqlite")
    else:
        with closing(sqlite3.connect(paths.data / "meta.db")) as db:
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    before = {p: p.read_bytes() for p in paths.data.glob("*.db")}
    config = paths.config_file.read_bytes() if paths.config_file.exists() else None
    critical = MagicMock()
    monkeypatch.setattr(app_module.QMessageBox, "critical", critical)
    failed = app_module.MainWindow()
    critical.assert_called_once()
    message = critical.call_args.args[2]
    assert expects[case] in message and message == failed.startup_error
    log = paths.logs / "soundexplorer.log"
    report = message + (log.read_text(encoding="utf-8") if log.exists() else "")
    assert secret not in report and str(tmp_path) not in report and "Traceback" not in report
    assert before == {p: p.read_bytes() for p in paths.data.glob("*.db")}
    assert config == (paths.config_file.read_bytes() if paths.config_file.exists() else None)
    if case == "migration":
        assert not paths.migration_marker.exists()


def test_library_failure_keeps_original_selection_and_settings(window, app_module, tmp_path):
    other = window.dbmgr.create("Offline")
    path = Path(other.path)
    other.conn.close()
    path.rename(tmp_path / "detached.db")
    original = window.db
    before = window._settings.copy()
    window._populate_lib_list()
    assert not window._switch_lib("Offline")
    assert window.db is original and window._lib_name == "Default DB"
    assert window._settings == before
    assert window.libList.currentItem().data(Qt.UserRole) == "Default DB"
    assert "Reconnect" in window.feedback.currentMessage()
    assert not path.exists() and not app_module.RUNTIME_PATHS.config_file.exists()


@pytest.mark.parametrize("invalid", ['{"broken"', '{"autosave":{"geometry":false}}'])
def test_corrupt_layout_is_preserved_and_warned_once(app_module, monkeypatch, invalid):
    paths = app_module.RUNTIME_PATHS
    paths.ensure_writable_directories()
    paths.layout_file.write_text(invalid, encoding="utf-8")
    warning = MagicMock()
    monkeypatch.setattr(app_module.QMessageBox, "warning", warning)
    win = app_module.MainWindow()
    win.close()
    until(lambda: win._closed)
    warning.assert_called_once()
    assert "restore a backup" in warning.call_args.args[2]
    assert paths.layout_file.read_text(encoding="utf-8") == invalid


def test_close_write_denied_keeps_settings_and_does_not_log_paths(window, app_module, monkeypatch):
    paths = app_module.RUNTIME_PATHS
    paths.config_file.write_text('{"font_size":12}', encoding="utf-8")
    original = Path.replace

    def denied(self, target):
        if target == paths.config_file:
            raise PermissionError(13, "private write error", str(target))
        return original(self, target)

    warning = MagicMock()
    monkeypatch.setattr(app_module.QMessageBox, "warning", warning)
    monkeypatch.setattr(Path, "replace", denied)
    window.close()
    until(lambda: window._closed)
    warning.assert_called_once()
    assert "write permissions" in warning.call_args.args[2]
    assert paths.config_file.read_bytes() == b'{"font_size":12}'
    assert not list(paths.config.glob("*.tmp"))
    log = (paths.logs / "soundexplorer.log").read_text(encoding="utf-8")
    assert "PermissionError" in log and "private write" not in log and str(paths.config) not in log


def test_recovery_and_scan_log_only_metrics(window, app_module, tmp_path):
    secret = "private-fx-folder"
    root = str(tmp_path / secret)
    window.db.begin_scan_sessions([root], "test")
    window._work._recovered_db_paths.clear()
    window._work.recover()
    assert window.db.conn.execute("SELECT status FROM scan_sessions").fetchone()[0] == "interrupted"
    scanner = app_module.Scanner([root], window.db)
    scanner.run()
    log = (app_module.RUNTIME_PATHS.logs / "soundexplorer.log").read_text(encoding="utf-8")
    assert "Recovered interrupted work" in log and "Scan metrics" in log and "FileNotFoundError" in log
    assert secret not in log and str(tmp_path) not in log and "db_path" not in log


def test_region_and_metadata_tasks(tmp_path, window, app_module, monkeypatch):
    import numpy as np
    import soundfile as sf

    from soundexplorer_core.metadata import read_bext_description
    from soundexplorer_core.regions import export_audio_region
    from soundexplorer_services.file_tasks import RegionTransfer

    first = tmp_path / "one.wav"
    second = tmp_path / "two.wav"
    samples = np.arange(8000, dtype=np.int16)
    other = window.dbmgr.create("Secondary")
    for file, db in [(first, window.db), (second, other)]:
        sf.write(file, samples, 48000, subtype="PCM_16")
        db.upsert(sample(file))
    editor = app_module.MetadataEditorDialog(
        [str(first), str(second)], window.db, window, sources={str(second): other.path}
    )
    messages = []
    monkeypatch.setattr(app_module.QMessageBox, "warning", lambda *a: messages.append(a[-1]))
    editor.fields["descr"].setText("BWF test")
    editor.modes["descr"].setCurrentText("Replace")
    editor._apply()
    assert not messages
    assert editor.changed
    for file, db in [(first, window.db), (second, other)]:
        assert db.get_by_path(str(file))["descr"] == "BWF test"
        assert read_bext_description(file) == "BWF test"
        assert np.array_equal(sf.read(file, dtype="int16")[0], samples)
    task = RegionTransfer(str(second), second.name, None, 48000, tmp_path / "transfer", 0.25, 0.75)
    task.start()
    assert task.wait(5000)
    assert not task.error
    assert np.array_equal(sf.read(task.output, dtype="int16")[0], samples[2000:6000])
    before = list(tmp_path.iterdir())
    with pytest.raises(InterruptedError):
        export_audio_region(first, tmp_path / "cancel.wav", 0, 8000, cancelled=lambda: True)
    assert set(before) == set(tmp_path.iterdir())


def test_region_transport_navigation(window, monkeypatch):
    window.tbl.setFocus()
    window.wav._auto_regions = [(0.1, 0.2), (0.3, 0.6)]
    window.player._total = 10000
    start = MagicMock()
    monkeypatch.setattr(window.player, "play", start)
    window.regions.start()
    start.assert_called_with(1000)
    window.regions.next()
    start.assert_called_with(3000)
    window.regions.previous()
    window.regions.previous()
    start.assert_called_with(1000)
    window.regions.cancel()
    assert not window.regions.active


def test_service_boundaries():
    import ast

    src = Path(__file__).resolve().parents[1] / "src"
    for package, forbidden in [
        ("soundexplorer_core", ("PySide6", "soundexplorer_services", "soundexplorer_ui")),
        ("soundexplorer_services", ("PySide6.QtWidgets", "soundexplorer_ui")),
        ("soundexplorer_ui", ()),
    ]:
        for path in (src / package).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf8"))):
                if isinstance(node, ast.ImportFrom):
                    assert node.module != "soundexplorer", path
                    assert not (node.module or "").startswith(forbidden), path
                    if package == "soundexplorer_services" and node.module == "PySide6":
                        assert all(alias.name != "QtWidgets" for alias in node.names), path
                if isinstance(node, ast.Import):
                    assert not any(alias.name == "soundexplorer" for alias in node.names), path
                    assert not any(alias.name.startswith(forbidden) for alias in node.names), path


@pytest.mark.parametrize("mode", ["dark", "light", "contrast", "graphite", "signal"])
def test_workspace_theme_and_vector_icons(window, mode):
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QColor, QIcon, QPalette
    from PySide6.QtWidgets import QToolTip

    from soundexplorer_ui import theme
    from soundexplorer_ui.icons import PATHS, icon, renderer

    for accent in ("#3d6e3d", "#a8ddfd", "#ff0000", "#ffffff", "#000000", "invalid"):
        theme.configure({"theme": mode, theme.accent_key(mode): accent})
        palette = theme.colors
        for surface in (
            palette.background,
            palette.surface,
            palette.field,
            palette.hover,
            theme.selection,
            theme.result_selection,
        ):
            for text in (palette.ink, palette.muted, theme.highlight):
                assert theme.contrast(text, surface) >= 4.5
        for surface in (palette.background, palette.surface, palette.field, palette.hover):
            assert theme.contrast(palette.control, surface) >= 3
        assert theme.contrast(QColor(*theme.ACCENT_RGB), theme.CANVAS) >= 4.5
    window._settings.update(theme=mode, accent_color="#3d6e3d")
    window._apply_theme()
    tooltip = QToolTip.palette()
    for group in (QPalette.Active, QPalette.Inactive, QPalette.Disabled):
        assert tooltip.color(group, QPalette.ToolTipText) == QColor(theme.colors.ink)
        assert tooltip.color(group, QPalette.ToolTipBase) == QColor(theme.colors.surface)
    assert not window.grab().isNull()
    for name in PATHS:
        assert renderer(name, theme.colors.ink).isValid()
        pixmap = icon(name).pixmap(QSize(18, 18), 2.0)
        assert pixmap.width() == 36
    assert icon("play").pixmap(18, 18, QIcon.Disabled).toImage() != icon("play").pixmap(18, 18).toImage()


def test_workspace_uses_inter_and_noto_for_mixed_filenames(window):
    from PySide6.QtGui import QFont, QTextLayout

    assert window.inp.font().pixelSize() == 14
    for view in (window.tbl, window.tbl.horizontalHeader(), window.folderTree, window.clips.list):
        assert view.font().pixelSize() == 13
        assert view.font().hintingPreference() == QFont.PreferNoHinting
    assert window.lPos.font().pixelSize() == 12
    layout = QTextLayout("Foley_盔甲撞击_01.wav", window.tbl.font())
    layout.beginLayout()
    layout.createLine().setLineWidth(500)
    layout.endLayout()
    assert {run.rawFont().familyName() for run in layout.glyphRuns()} == {"Inter", "Noto Sans SC"}


def test_title_menu_uses_grayscale_linear_light_in_both_workspaces(window):
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QColor, QFont
    from PySide6.QtWidgets import QMenu, QPushButton

    from soundexplorer_ui import theme
    from soundexplorer_ui.ui_text import _text_ramp

    # Half coverage in linear light encodes to 188 in sRGB.
    assert QColor(_text_ramp("#ffffff", "#000000")[128]).red() == 188

    def check_label(image, ink, surface):
        pixels = {image.pixel(x, y) for y in range(image.height()) for x in range(image.width())}
        assert len(pixels) > 8  # Catch missing text as well as unblended edges.
        assert pixels <= set(_text_ramp(ink, surface)) | {QColor(surface).rgb()}

    trigger = window.titleBar.findChildren(QPushButton, "menuTrigger")[-1]
    trigger.setText("视图")
    assert trigger.font().weight() == QFont.Medium
    assert trigger.font().hintingPreference() == QFont.PreferNoHinting
    for button, ink in ((window.bCreate, theme.colors.disabled), (window.bList, theme.colors.ink)):
        button.click()
        QApplication.processEvents()
        assert trigger.isEnabled() == (button is window.bList)
        rect = trigger.rect().adjusted(4, 3, -4, -3).translated(trigger.mapTo(window, QPoint()))
        check_label(window.grab(rect).toImage(), ink, theme.workspace_background())

    menu = trigger.findChild(QMenu)
    menu.ensurePolished()
    menu.resize(menu.sizeHint())
    menu.setActiveAction(menu.actions()[0])
    assert menu.font().weight() == QFont.Normal
    for action, ink, surface in (
        (menu.actions()[0], theme.highlight, theme.selection),
        (menu.actions()[1], theme.colors.ink, theme.colors.surface),
    ):
        rect = menu.actionGeometry(action).adjusted(5, 2, -5, -2)
        check_label(menu.grab(rect).toImage(), ink, surface)


def test_upgrade_old_font_defaults_preserves_custom_choices(app_module):
    from soundexplorer_services.preferences import Preferences

    paths = app_module.RUNTIME_PATHS
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    store = Preferences(paths)
    for family, size in (("Segoe UI", 13), ("Arial", 12)):
        old = dict(config_version=2, font_family=family, font_size=size)
        paths.config_file.write_text(json.dumps(old), encoding="utf-8")
        cfg = store.load_config()
        expected = ("Inter", 14) if family == "Segoe UI" else ("Arial", 12)
        assert (cfg["font_family"], cfg["font_size"]) == expected

    assert store.save_config(dict(cfg, font_family="Segoe UI", font_size=13))
    reopened = store.load_config()
    assert (reopened["font_family"], reopened["font_size"]) == ("Segoe UI", 13)


def test_audio_readouts_use_tabular_inter_after_theme_change(window):
    from PySide6.QtGui import QFont, QFontInfo, QFontMetricsF

    from soundexplorer_ui import theme
    from soundexplorer_ui.results import COL_DURATION, COL_LOUDNESS, COL_RATE, DEFAULT_COL_WIDTHS

    for family, size in (("Arial", 12), ("Segoe UI", 18)):
        window._settings.update(font_family=family, font_size=size)
        window._apply_theme()
        QApplication.processEvents()
        fonts = [
            window.lPos.font(),
            window.lDur.font(),
            window.lInfo.font(),
            theme.numeric_font(window.wav),
            theme.numeric_font(window.tbl),
        ]
        for font in fonts:
            assert QFontInfo(font).family() == "Inter"
            assert font.hintingPreference() == QFont.PreferNoHinting
            metrics = QFontMetricsF(font)
            assert len({metrics.horizontalAdvance(digit) for digit in "0123456789"}) == 1
            assert metrics.horizontalAdvance("11:11.111") == metrics.horizontalAdvance("00:00.000")
        table_metrics = QFontMetricsF(theme.numeric_font(window.tbl))
        for column, text in ((COL_DURATION, "59.999 s"), (COL_RATE, "192 kHz"), (COL_LOUDNESS, "-17.5 dBFS")):
            assert table_metrics.horizontalAdvance(text) <= DEFAULT_COL_WIDTHS[column] - 12


def test_workspace_panels_restore_hidden_sizes(window):
    w = window
    w.resize(1280, 720)
    QApplication.processEvents()
    w.hSplit.setSizes([245, 1100])
    w.centerRightSplit.setSizes([780, 304])
    QApplication.processEvents()
    widths = w.hSplit.sizes()[0], w.centerRightSplit.sizes()[1]
    w.bSidebar.click()
    w.bToggleInfo.click()
    QApplication.processEvents()
    saved = w._gather_layout()
    assert not saved["show_sidebar"] and not saved["show_info_panel"]
    w._reset_layout()
    assert w._apply_layout(saved)
    assert w.sidebar.isHidden() and w.infoPanel.isHidden()
    w.bSidebar.click()
    w.bToggleInfo.click()
    QApplication.processEvents()
    # restoreGeometry clamps to the offscreen platform’s 800px display.
    w.resize(1280, 720)
    for _ in range(3):
        QApplication.processEvents()
    assert (w.hSplit.sizes()[0], w.centerRightSplit.sizes()[1]) == widths
    assert w._apply_layout({"hSplit": [0, 1220], "centerRight": [1220, 0]})
    assert w.sidebar.isHidden() and w.infoPanel.isHidden()


def test_workspace_density_and_controls(window):
    w = window
    w.resize(1280, 720)
    QApplication.processEvents()
    assert w.bAnalyzer.isVisible() and w.bPlay.accessibleName() == "Play (Space)"
    icon_only = (w.bPlay, w.bStop, w.bLoop, w.bReverse, w.bMatch)
    for button in icon_only:
        assert not button.text() and not button.icon().isNull()
        assert button.toolTip() and button.accessibleName() == button.toolTip()
    assert 36 <= w.titleBar.height() <= 40
    assert 30 <= w.tabBar.height() <= 34
    assert 40 <= w.inp.height() <= 44
    assert w.tabBar.y() < w.inp.y()
    assert 26 <= w.tbl.verticalHeader().defaultSectionSize() <= 32
    assert 180 <= w.wav.height() <= 240
    assert 40 <= w.transport.height() <= 48
    assert not hasattr(w, "cbLib")
    assert w.histList.isVisible()
    assert not any(hasattr(w, key) for key in ("bHistory", "bUCS", "bMeta", "bColVis"))
    assert w.feedback.isHidden() and w.task.isHidden()
    w.resize(930, 570)
    w._settings.update(font_size=18, font_family="Arial")
    w._apply_theme()
    for i in range(4):
        QApplication.processEvents()
    assert w.width() <= 930
    assert w.inp.width() >= 190
    for tool in (w.bFilters, w.personalFilters.button, w.bOnlyMarked, w.bAnalyzer):
        assert tool.isVisible() and not tool.text() and tool.accessibleName() and tool.toolTip()
        assert abs(tool.geometry().center().y() - w.inp.geometry().center().y()) <= 1
    assert w.spdLabel.geometry().right() < w.transport.width()
    assert all(not button.text() for button in icon_only)
    w.bPlay.set_command("pause", "Pause", "Pause playback")
    assert w.bPlay.property("playing") and not w.bPlay.text()
    for button in (
        w.bNewTab,
        w.bMgr,
        w.bAddLib,
        w.bSettings,
        w.bSaveLayout,
        w.bOnlyMarked,
        w.bPlay,
        w.bToggleInfo,
        w.bSidebar,
    ):
        assert button.toolTip() and button.accessibleName() and not button.icon().isNull()
    w.resize(1500, 850)
    QApplication.processEvents()
    assert w.bAnalyzer.isVisible() and w.bPlay.accessibleName() == "Pause playback"
    assert all(not button.text() and not button.icon().isNull() for button in icon_only)
    w.bPlay.set_command("play", "Play", "Play (Space)")
    assert not w.bPlay.text() and w.bPlay.toolTip() == "Play (Space)"
    w._on_tab_lock_toggle(0)
    assert not w.tabBar.tabIcon(0).isNull()
    assert not w.tabBar.tabText(0).startswith("🔒")


def test_toast_floats_without_moving_results_and_expires(window):
    window.resize(1280, 720)
    QApplication.processEvents()
    table = window.tbl.geometry()
    preview = window.wav.geometry()
    toast = window.statusBar()
    toast.showMessage("Settings saved")
    QApplication.processEvents()
    assert toast.isVisible() and toast.testAttribute(Qt.WA_TransparentForMouseEvents)
    assert toast.parentWidget() is window.centralWidget()
    assert window.tbl.geometry() == table and window.wav.geometry() == preview
    assert toast.width() < 240 and toast.height() >= toast.fontMetrics().height()
    window.resize(930, 570)
    QApplication.processEvents()
    assert toast.x() == 12 and 12 <= window.centralWidget().height() - toast.geometry().bottom() <= 60
    window.bSidebar.click()
    QApplication.processEvents()
    assert toast.geometry().bottom() < window.transport.mapTo(window.centralWidget(), window.transport.rect().topLeft()).y()
    message = "Read failed · " + "take" * 100 + ".wav"
    toast.showMessage(message, 60)
    assert toast.currentMessage() == message and toast.width() <= 480
    assert toast.accessibleName() == message and toast.text().endswith(".wav")
    until(toast.isHidden)
    assert not toast.currentMessage()


def test_feedback_and_cancel_are_bound_to_current_job(window):
    old, current = MagicMock(), MagicMock()
    row = window.task
    row.report(old, "Indexing", 1, 10)
    row.report(current, "Analysis", 2, 10)
    row.finish(old)
    assert row.isVisible() and row.progress.value() == 2
    window.feedback.showMessage("Read failed", 10000)
    row.cancel.click()
    row.report(current, "Analysis", 3, 10)
    assert row.text.toolTip() == "Stopping…"
    assert not row.cancel.isEnabled()
    current.cancel.assert_called_once()
    old.cancel.assert_not_called()
    row.finish(current)
    assert row.isHidden() and window.feedback.currentMessage() == "Read failed"
    window.feedback.clearMessage()
    assert window.feedback.isHidden()


def test_scan_cancel_button_stops_automatic_resume(window, app_module):
    scanner = app_module.Scanner([], window.db)
    window.task.report(scanner, "Discovering")
    window.task.cancel.click()
    assert scanner._stop and scanner._manual_stop
    window.task.finish(scanner)


def test_task_coalesces_updates_but_keeps_transitions_immediate(window):
    row = window.task
    job, other = MagicMock(), MagicMock()
    row.report(job, "Discovering")
    row.report(job, "Indexing 0/100", 0, 100)
    for i in range(1, 70):
        row.report(job, f"Indexing {i}/100", i, 100)
    assert row.progress.value() == 0
    until(lambda: row.progress.value() == 69)
    assert row.progress.accessibleName() == "Indexing 69/100"
    row.report(job, "Indexing 70/100", 70, 100)
    row.report(job, "Indexing 100/100", 100, 100)
    assert row.progress.value() == 100
    row.report(other, "Analysis", 1, 3)
    row.report(other, "Analysis", 2, 3)
    row.request_cancel()
    QTest.qWait(120)
    assert row.text.toolTip() == "Stopping…" and row.progress.value() == 1
    row.finish(other)
    row.report(job, "Indexing", 2, 50)
    row.report(job, "Indexing", 3, 50)
    row.finish(job)
    QTest.qWait(120)
    assert row.isHidden() and row.progress.value() == 2


def test_theme_preference_preserves_custom_accent(window, app_module, monkeypatch):
    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    settings = dict(
        window._settings, accent_color="#ad55ef", font_family="Microsoft YaHei UI", font_size=12, show_lib_bar=False
    )
    dialog = app_module.SettingsDialog(settings, window, paths=app_module.RUNTIME_PATHS)
    dialog.cbTheme.setCurrentIndex(dialog.cbTheme.findData("light"))
    dialog.accept()
    assert dialog.settings["theme"] == "light"
    for key in ("font_size", "font_family", "accent_color", "show_lib_bar"):
        assert dialog.settings[key] == settings[key]


def test_graphite_switch_restores_accent_layout_and_waveform(window, app_module, monkeypatch):
    from soundexplorer_ui import theme

    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    window._settings.update(theme="dark", accent_color="#ad55ef")
    window._apply_theme()
    wave = window.wav
    wave.load_summary([[0.8, -0.8]] * 100, 48000, 2, colors=[(90, 140, 255)])
    wave.set_pos(0.5)
    QApplication.processEvents()
    original = wave._render_waveform_layer().toImage()
    layout = window._gather_layout()
    dialog = app_module.SettingsDialog(window._settings, window, paths=app_module.RUNTIME_PATHS)
    dialog.cbTheme.setCurrentIndex(dialog.cbTheme.findData("graphite"))
    assert dialog.cbColor.currentData() == theme.GRAPHITE_ACCENT
    dialog.cbTheme.setCurrentIndex(dialog.cbTheme.findData("dark"))
    assert dialog.cbColor.currentData() == "#ad55ef"
    dialog.cbTheme.setCurrentIndex(dialog.cbTheme.findData("graphite"))
    dialog.accept()
    window._settings.update(dialog.settings)
    window._apply_theme()
    QApplication.processEvents()
    assert theme.highlight == theme.GRAPHITE_ACCENT
    assert window._settings["accent_color"] == "#ad55ef"
    current = window._gather_layout()
    for key in ("hSplit", "vSplit", "centerRight", "sbSplit", "columns", "compact_rows"):
        assert current[key] == layout[key]
    assert wave._render_waveform_layer().toImage() != original
    layer = wave._render_waveform_layer().cacheKey()
    wave.set_pos(0.75)
    assert not wave.grab().isNull()
    assert wave._render_waveform_layer().cacheKey() == layer
    window._settings["theme"] = "dark"
    window._apply_theme()
    QApplication.processEvents()
    assert wave._render_waveform_layer().toImage() == original


@pytest.mark.parametrize("scale", [1.25, 1.5, 1.75, 2.0])
def test_mixed_dpi_layout_roundtrip(tmp_path, monkeypatch, scale):
    """Use a separate Qt process so both virtual screens exist before QApplication."""
    import subprocess
    import sys

    screens = [
        dict(name="Primary", x=0, y=0, width=1920, height=1080),
        dict(name="Secondary", x=1920, y=0, width=2560, height=1440),
    ]
    (tmp_path / "screens.json").write_text(json.dumps({"screens": screens}))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen:configfile=screens.json")
    monkeypatch.setenv("QT_SCREEN_SCALE_FACTORS", f"Primary=1;Secondary={scale}")
    monkeypatch.setenv("QT_SCALE_FACTOR", "1")
    script = """
import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import soundexplorer as se
from PySide6.QtWidgets import QApplication
app=QApplication([])
assert all(p.resolve().is_relative_to(Path.cwd()) for p in (
    se.RUNTIME_PATHS.data,se.RUNTIME_PATHS.config,se.RUNTIME_PATHS.legacy,se.RUNTIME_PATHS.transfer))
se.MainWindow._resume_interrupted_work=lambda self:None
se._resolve_audio_device=lambda cfg:(None,"")
window=se.MainWindow()
window.show()
app.processEvents()
assert window.bAnalyzer.isVisible() and window.bPlay.accessibleName()=="Play (Space)"
def check(scale):
    for _ in range(4):
        app.processEvents()
    assert window.devicePixelRatioF()==scale
    for button in (window.bPlay, window.bStop, window.bLoop, window.bReverse, window.bMatch):
        assert not button.text() and not button.icon().isNull()
    assert window.hSplit.sizes()[0]==220 and window.centerRightSplit.sizes()[1]==280
    assert window.wav.height() in range(180,241)
window.resize(1250,720)
window.move(200,100)
check(1)
window.move(2100,100)
check(float(sys.argv[2]))
saved=window._gather_layout()
window.move(100,100)
check(1)
assert window._apply_layout(saved)
check(float(sys.argv[2]))
window.showMaximized()
check(float(sys.argv[2]))
assert window.isMaximized()
window.showNormal()
check(float(sys.argv[2]))
assert window.width()==1250
window.close()
"""
    subprocess.run(
        [sys.executable, "-B", "-c", script, str(Path(__file__).resolve().parents[1]), str(scale)],
        cwd=tmp_path,
        check=True,
        timeout=30,
    )


def test_scan_cancellation_releases_task_row(window, tmp_path, monkeypatch):
    from threading import Event

    from soundexplorer_services.workers import Scanner

    started = Event()
    release = Event()
    run = Scanner.run

    def wait_for_cancel(scanner):
        started.set()
        release.wait(5)
        run(scanner)

    monkeypatch.setattr(Scanner, "run", wait_for_cancel)
    directory = tmp_path / "test_audio"
    directory.mkdir()
    window._start_scan([str(directory)])
    try:
        until(started.is_set)
        assert window.task.owner is window._scanner
        window.task.cancel.click()
        assert window._scanner._stop
    finally:
        release.set()
    until(lambda: not window._scan_active)
    assert window.task.isHidden()
    assert window.feedback.currentMessage().startswith("Scan interrupted")


def test_filters_history_tabs_and_scan(window, app_module, tmp_path):
    from soundexplorer_core.storage import AudioFilters
    from soundexplorer_ui.tabs import TabState

    w = window
    filters = AudioFilters("metal", 0.1, 0.5, 2)
    base = tmp_path / "A_B"
    items = [
        dict(sample(base / f"slam_{i}.wav", dur), cat=cat, ch=ch)
        for i, (dur, cat, ch) in enumerate(
            [
                (0.1, "Metal", 2),
                (0.5, "Metal", 2),
                (0.3, "Wood", 2),
                (0.501, "Metal", 2),
                (0.099, "Metal", 2),
                (0.2, "Metal", 1),
            ]
        )
    ]
    items.append(dict(sample(tmp_path / "AxB" / "slam_6.wav", 0.3), cat="Metal", ch=2))
    w.db.upsert_many(items)
    w._folder_filter = str(base)
    w._set_filters(filters, False)
    query = '"slam" -glass'
    w.inp.setText(query)
    w._on_search_committed(query)
    wait_results(w, 2)
    assert [r["name"] for r in w.tbl.model().rows] == ["slam_0.wav", "slam_1.wav"]
    assert w.bClearFilters.isVisible() and "Stereo" in w.bClearFilters.toolTip()
    assert str(base) in w.bClearFilters.toolTip()
    w.bClearFilters.click()
    wait_results(w, 7)
    assert w.bClearFilters.isHidden()
    assert w.inp.text() == query and w._filters == AudioFilters()
    w._on_hist_clicked(w.histList.item(0))
    wait_results(w, 2)
    assert w._filters == filters
    w.bOnlyMarked.click()
    wait_results(w, 0)
    w._on_tab_duplicate(1)
    assert w.bOnlyMarked.isChecked() and w._filters == filters
    w._capture_tab()
    tab = TabState.restore(json.loads(json.dumps(w._active_tab.serialize())))
    assert tab.filters == filters and tab.marked
    w.tabBar.setCurrentIndex(0)
    wait_results(w, 7)
    assert not w.bOnlyMarked.isChecked() and w._filters == AudioFilters()
    w.tabBar.setCurrentIndex(1)
    w.bOnlyMarked.click()
    wait_results(w, 2)
    new = [dict(sample(base / f"slam_{i}.wav", 0.2), cat="Metal", ch=i - 5) for i in (7, 8)]
    w.db.upsert_many(new)
    w._search.refresh_paths([r["path"] for r in new])
    wait_results(w, 3)
    assert w.tbl.model().rows[-1]["name"] == "slam_7.wav"


def test_filter_dialog_and_category_source(window, tmp_path):
    from PySide6.QtWidgets import QDialogButtonBox

    from soundexplorer_ui.search_controls import FilterDialog

    window.db.upsert_many([dict(sample(tmp_path / "door.wav"), cat="Doors")])
    d = FilterDialog(window._filters, window)
    d.token = 12
    window._search.categories.connect(d.load_categories)
    window._search.request_categories(window._databases(), 12)
    d.category.setEditText("Do")
    until(lambda: d.category.findText("Doors") >= 0)
    assert d.category.currentText() == "Do"
    d.lower.setValue(2)
    d.upper.setValue(1)
    assert not d.buttons.button(QDialogButtonBox.Ok).isEnabled()
    d.reset()
    assert d.values() == window._filters
    assert d.buttons.button(QDialogButtonBox.Ok).isEnabled()


def test_suggestion_input_and_stale_results(window, tmp_path):
    w = window
    w.db.upsert_many(
        [
            dict(
                sample(tmp_path / "anvil.wav"),
                cat="Metalwork",
                metadata_json=json.dumps({"Keywords": "Zinc panel;Clanging"}),
            )
        ]
    )
    w.search_history.add("zinc -glass", w._lib_name, "", None, 1)
    w._update_hist_list()
    inp = w.inp
    popup = inp._popup
    w.activateWindow()
    inp.setFocus()
    until(inp.hasFocus)
    inp.setText("zin")
    until(popup.isVisible)
    assert popup.item(0).text() == "zinc -glass"
    tag = popup.findItems('"Zinc panel"', Qt.MatchExactly)[0]
    old = inp._token
    QTest.mouseClick(popup.viewport(), Qt.LeftButton, pos=popup.visualItemRect(tag).center())
    assert inp.text() == '"Zinc panel"' and not popup.isVisible()
    wait_results(w, 1)
    inp.show_matches(old, ["Zinger"])
    assert not popup.isVisible()
    inp.setText("anvil | -glass metalw")
    until(popup.isVisible)
    QTest.keyClick(inp, Qt.Key_Tab)
    assert inp.text() == "anvil | -glass Metalwork"
    inp.setText("zin")
    until(popup.isVisible)
    QTest.keyClick(inp, Qt.Key_Return)
    wait_results(w, 1)
    assert w.search_history.recent(1)[0][0] == "zin"


def test_live_query_keeps_populated_rows_and_suggestions_until_replacement(window, tmp_path):
    window.db.upsert_many([sample(tmp_path / "bodyarmor.wav"), sample(tmp_path / "bell.wav")])
    window.activateWindow()
    window.inp.setFocus()
    until(window.inp.hasFocus)
    window.inp.setText("b")
    window._refresh()
    wait_results(window, 2)
    until(window.inp._popup.isVisible)
    model = window.tbl.model()
    resets = []
    model.modelReset.connect(lambda: resets.append(model.rowCount()))
    window.inp.setText("bo")
    window._refresh()
    assert window.inp._popup.isVisible() and model.rowCount() == 2
    wait_results(window, 1)
    assert resets == [1]
    window.inp.setText("absent")
    window._refresh()
    assert model.rowCount() == 1
    wait_results(window, 0)
    assert resets == [1, 0]


def test_empty_failure_retry_and_count(window, tmp_path, monkeypatch):
    from soundexplorer_services import search

    w = window
    wait_results(w, 0)
    assert w.searchNotice.action.text() == "Add folder"
    w.db.upsert_many([sample(tmp_path / "rain.wav")])
    w.inp.setText("missing")
    w._refresh()
    wait_results(w, 0)
    assert w.searchNotice.action.text() == "Clear search"
    w.searchNotice.action.click()
    wait_results(w, 1)
    assert w.searchNotice.isHidden() and not w.inp.text()
    with monkeypatch.context() as context:
        context.setattr(search, "run_search", MagicMock(side_effect=OSError("locked")))
        w.inp.setText("rain")
        w._on_search_committed("rain")
        assert w.cnt.text() == "Searching…"
        until(lambda: w.cnt.text() == "Failed")
        assert w.searchNotice.action.text() == "Retry" and "locked" in w.searchNotice.label.toolTip()
    w.searchNotice.action.click()
    wait_results(w, 1)
    assert w.searchNotice.isHidden() and w.search_history.recent()[0][0] == "rain"
    w.tbl.set_rows(rows(1234))
    w._show_count()
    assert w.cnt.text() == "1,234 files"


def test_freeze_density_and_adaptive_columns(window, app_module, tmp_path):
    from soundexplorer_ui.controls import elide_filename
    from soundexplorer_ui.results import COL_CHANNELS, COL_FORMAT, COL_LIBRARY, COL_LOUDNESS, COL_RATE

    w = window
    wait_results(w, 0)
    w.resize(1280, 720)
    t = w.tbl
    h = t.horizontalHeader()
    assert [h.logicalIndex(i) for i in range(h.count())] == app_module.DEFAULT_COL_ORDER
    until(lambda: t.isColumnHidden(COL_LIBRARY))
    assert t.isColumnHidden(COL_FORMAT)
    w.bSidebar.click()
    w.bToggleInfo.click()
    until(lambda: not t.isColumnHidden(COL_LIBRARY))
    w.bSidebar.click()
    w.bToggleInfo.click()
    until(lambda: t.isColumnHidden(COL_LIBRARY))
    data = rows(150)
    file = tmp_path / "Very_Long_Metal_Sheet_Scrape_Down_Take_03.wav"
    file.write_bytes(b"")
    data[35].update(name=file.name, path=str(file), rate=44100, channels=6, loudness_rms=-17)
    t.set_rows(data)
    model = t.model()
    filename = model.index(35, COL_FILENAME)
    assert filename.data(Qt.ToolTipRole) is None
    assert filename.data(Qt.UserRole) == filename.data(Qt.AccessibleDescriptionRole) == str(file)
    explanation = model.headerData(COL_LOUDNESS, Qt.Horizontal, Qt.ToolTipRole)
    assert "averaged to mono" in explanation
    assert explanation in model.index(35, COL_LOUDNESS).data(Qt.ToolTipRole)
    assert model.index(35, COL_LOUDNESS).data(Qt.AccessibleDescriptionRole) == explanation
    assert [model.index(35, col).data() for col in (COL_RATE, COL_CHANNELS, COL_LOUDNESS)] == [
        "44.1 kHz",
        "6 ch",
        "-17.0 dBFS",
    ]
    space = t.fontMetrics().horizontalAdvance("Ver…Take_03.wav")
    assert elide_filename(file.name, t.fontMetrics(), space).endswith("Take_03.wav")
    t.horizontalScrollBar().setValue(160)
    frozen = t.frozen
    until(frozen.isVisible)
    t.verticalScrollBar().setValue(33)
    assert frozen.verticalScrollBar().value() == 33 and t.rowViewportPosition(35) == frozen.rowViewportPosition(35)
    t.blockSignals(True)
    QTest.mouseClick(frozen.viewport(), Qt.LeftButton, pos=frozen.visualRect(model.index(35, 1)).center())
    t.blockSignals(False)
    assert t.get_selected_paths() == [str(file)] and frozen._selected_drag_paths() == [str(file)]
    assert frozen.isVisible()
    w._loaded_fp = str(file)
    w.wav.set_playing(True)
    assert t.playing_path == str(file)
    w.wav.set_playing(False)
    assert not t.playing_path
    old = t.rowHeight(35)
    t.compact = True
    t.pin_name = False
    t.auto_library = False
    w.bFoldHistory.click()
    saved = w._gather_layout()
    w._reset_layout()
    assert w._apply_layout(saved)
    until(lambda: frozen.isHidden())
    wait_results(w, 0)
    t.set_rows(data)
    assert t.rowHeight(35) < old and t.rowHeight(35) == frozen.rowHeight(35)
    assert w.histList.isHidden() and not t.pin_name and not t.auto_library
    w.bFoldHistory.click()
    assert w.histList.isVisible()


def test_legacy_search_history_migration(tmp_path):
    import sqlite3

    from soundexplorer_core.storage import SearchHistoryDB

    path = tmp_path / "search_history.db"
    legacy = sqlite3.connect(path)
    legacy.execute(
        "CREATE TABLE history(id INTEGER PRIMARY KEY,query TEXT,lib_name TEXT,folder_filter TEXT,collection_id INTEGER,result_count INTEGER,ts REAL)"
    )
    legacy.execute("INSERT INTO history VALUES(1,'glass','SFX','',NULL,23,1)")
    legacy.commit()
    legacy.close()
    history = SearchHistoryDB(tmp_path)
    assert history.recent() == [("glass", "SFX", "", None, 23, 1)]
    assert json.loads(history.recent(with_filters=True)[0][-1]) == {}
    history.add("wind", "SFX", "", None, 9, filters={"channels": 2})
    history.conn.close()
    again = SearchHistoryDB(tmp_path)
    assert json.loads(again.recent(with_filters=True)[0][-1]) == {"channels": 2}
    assert len(again.recent()) == 2
    again.conn.close()


def test_similarity_failure_exit_and_retry(window, tmp_path):
    w = window
    path = tmp_path / "glass.wav"
    w.db.upsert_many([sample(path)])
    w._refresh()
    wait_results(w, 1)
    w._search_by_similarity(str(path))
    until(lambda: w.cnt.text() == "Failed")
    assert w.similarity.label.accessibleName().startswith("Similarity unavailable")
    assert "two files" in w.searchNotice.label.toolTip()
    w.db.upsert_many([sample(tmp_path / "metal.wav")])
    w.searchNotice.action.click()
    wait_results(w, 2)
    assert w.similarity.label.accessibleName().startswith("Sorted by similarity")
    assert w.similarity.label.toolTip() == str(path)
    header = w.tbl.horizontalHeader()
    header.setSortIndicator(0, Qt.DescendingOrder)
    assert header.sortIndicatorSection() == COL_FILENAME
    w.similarity.action.click()
    wait_results(w, 2)
    assert w.similarity.isHidden() and w.searchNotice.isHidden()


def test_hour_transient_selection_and_export(window, tmp_path):
    import numpy as np
    import soundfile as sf

    from soundexplorer_services.file_tasks import RegionTransfer
    from soundexplorer_ui.timeline import timecode

    # Real hour-long seekable FLAC. Silence keeps the fixture small on disk.
    rate = 8000
    source = tmp_path / "field.flac"
    silence = np.zeros(rate * 60, dtype=np.int16)
    impulse = np.arange(1, 41, dtype=np.int16) * 512
    start = rate * 3599 + 7
    with sf.SoundFile(source, "w", samplerate=rate, channels=1, subtype="PCM_16") as out:
        for _ in range(59):
            out.write(silence)
        silence[-rate + 7 : -rate + 47] = impulse
        out.write(silence)
    wav = window.wav
    wav.load_summary([[1, -1]], rate, 3600, str(source))
    wav.select_frames(start, start + len(impulse))
    assert wav.selection_range() and window.bZoomRange.isEnabled()
    window.bZoomRange.click()
    assert wav.timeline.start < start and wav.timeline.end > start + len(impulse)
    assert timecode(start, rate, True) == "59:59.000875"
    until(lambda: wav.detail is not None)
    assert wav.detail.shape == (1, wav.timeline.span)
    offset = start - wav.timeline.start
    assert np.array_equal(wav.detail[0, offset : offset + 40] * 32768, impulse)
    job = RegionTransfer(
        str(source), source.name, None, rate, tmp_path / "out", *wav.timeline.selection, frames=rate * 3600
    )
    job.run()
    assert not job.error and job.output
    assert np.array_equal(sf.read(job.output, dtype="int16")[0], impulse)
    window.bFitAll.click()
    assert wav.timeline.span == rate * 3600 and wav.detail is None
    window.bClearRange.click()
    assert not wav.selection_range() and not window.bZoomRange.isEnabled()


def test_wave_selection_crosses_drag_strip_without_rebuilding_layer(window):
    from PySide6.QtCore import QPoint

    wave = window.wav
    wave.load_summary([[0.5, -0.5]], 8000, 1, regions=[(0.1, 0.9)])
    view = wave.timeline
    width = wave.width()
    height = wave.plot_height
    lower = wave.height() - height // 5
    left, right = width // 3, width * 2 // 3
    selected = view.frame(left, width), view.frame(right, width)
    wave.grab()
    layer = wave._waveform_layer
    QTest.mousePress(wave, Qt.LeftButton, pos=QPoint(left, lower - 1))
    QTest.mouseMove(wave, QPoint(right, lower))
    QTest.mouseRelease(wave, Qt.LeftButton, pos=QPoint(right, lower))
    assert view.selection == selected and wave.plot_height == height
    wave.grab()
    assert wave._waveform_layer is layer
    wave.select_frames(2400, 2401)
    pixel = view.pixel(2400, width)
    assert wave._drag_target(QPoint(pixel, lower)) == (2400, 2401)
    assert wave._drag_target(QPoint(pixel + 1, lower)) == (800, 7200)


def test_wave_redraw_shift_click_and_escape(window, monkeypatch):
    from PySide6.QtCore import QPoint

    wave = window.wav
    wave.load_summary([[0.5, -0.5]], 48000, 1, regions=[(0.05, 0.95)])
    export = MagicMock()
    monkeypatch.setattr(wave, "_start_real_drag", export)
    spots = []
    wave.spot.connect(spots.append)
    width = wave.width()
    view = wave.timeline
    view.view(12000, width)
    wave.select_frames(12000, 12000 + width)
    for y, modifier in ((wave.height() // 2, Qt.NoModifier), (wave.height() - 2, Qt.ShiftModifier)):
        QTest.mousePress(wave, Qt.LeftButton, modifier, QPoint(160, y))
        QTest.mouseMove(wave, QPoint(50, y))
        QTest.mouseRelease(wave, Qt.LeftButton, modifier, QPoint(50, y))
        assert view.selection == (12050, 12160)
    export.assert_not_called()
    QTest.mouseClick(wave, Qt.LeftButton, pos=QPoint(100, wave.height() - 1))
    assert view.selection is None and not spots and not window.bClearRange.isEnabled()
    QTest.mouseClick(wave, Qt.LeftButton, pos=QPoint(100, 50))
    assert spots == [12100 / 48000]
    wave.select_frames(12050, 12160)
    window.tbl.setFocus()
    QTest.keyClick(window.tbl, Qt.Key_Escape)
    assert view.selection is None and not window.bZoomRange.isEnabled()
    window.inp.setFocus()
    QTest.mousePress(wave, Qt.LeftButton, pos=QPoint(30, 50))
    QTest.mouseMove(wave, QPoint(200, 50))
    assert wave.hasFocus() and view.selection
    QTest.keyClick(QApplication.focusWidget(), Qt.Key_Escape)
    QTest.mouseRelease(wave, Qt.LeftButton, pos=QPoint(200, 50))
    assert view.selection is None and len(spots) == 1


def test_wave_zoom_pan_edges_and_single_frame(window):
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QWheelEvent

    wav = window.wav
    wav.load_summary([[0.5, -0.1]], 48000, 3600, regions=[(0.1, 0.9)])
    v = wav.timeline
    w = wav.width()
    x = w // 3
    anchor = v.frame(x, w)

    def wheel(mod):
        event = QWheelEvent(
            QPointF(x, 50), QPointF(x, 50), QPoint(), QPoint(0, 120), Qt.NoButton, mod, Qt.NoScrollPhase, False
        )
        QApplication.sendEvent(wav, event)

    wheel(Qt.NoModifier)
    assert abs(v.frame(x, w) - anchor) <= 1 and v.span < v.frames
    start = v.start
    wheel(Qt.ControlModifier)
    assert wav.vzoom > 1 and v.start == start
    QTest.mouseDClick(window.zoomSld, Qt.LeftButton)
    assert wav.vzoom == 1
    QTest.mousePress(wav, Qt.MiddleButton, pos=QPoint(x, 50))
    QTest.mouseMove(wav, QPoint(x + 80, 50))
    QTest.mouseRelease(wav, Qt.MiddleButton, pos=QPoint(x + 80, 50))
    assert v.start < start
    # Drag backwards through an auto region, with Shift overriding region transfer.
    v.view(50000000, w)
    QTest.mousePress(wav, Qt.LeftButton, Qt.ShiftModifier, QPoint(130, 55))
    QTest.mouseMove(wav, QPoint(80, 55))
    QTest.mouseRelease(wav, Qt.LeftButton, Qt.ShiftModifier, QPoint(80, 55))
    assert v.selection == (50000080, 50000130)
    QTest.mousePress(wav, Qt.LeftButton, pos=QPoint(130, 55))
    QTest.mouseRelease(wav, Qt.LeftButton, pos=QPoint(81, 55))
    assert v.selection == (50000080, 50000081)
    window.bZoomRange.click()
    assert v.span == 3
    assert len(list(v.ticks(w, 90))) <= 3
    assert not wav.grab().isNull()
    window.bClearRange.click()
    wav.load_summary([[0.3, -0.5]], 44100, 1)
    assert not v.selection and wav.timeline.span == 44100
    wav._detail_ready(wav._reader.generation - 1, "stale")
    assert wav.detail is None


def test_detail_reader_chunk_boundaries_and_cancellation():
    from threading import Event

    import numpy as np

    from soundexplorer_services.waveform_detail import window_peaks

    data = np.random.default_rng(13).normal(size=(275000, 6)).astype(np.float32)
    event = Event()
    peaks = window_peaks("", data, 31, 274993, 327, event)
    edges = np.linspace(31, 274993, 328, dtype=np.int64)
    expected = np.array([np.abs(data[a:b]).max(axis=0) for a, b in zip(edges, edges[1:])])
    assert np.array_equal(peaks.T, expected)
    event.set()
    assert window_peaks("", data, 0, len(data), 640, event) is None


def test_six_channel_region_drag_lifecycle(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    from soundexplorer_services.file_tasks import RegionTransfer
    from soundexplorer_ui import waveform

    wav = window.wav
    samples = np.arange(12000, dtype=np.int16).reshape(-1, 6)
    src = tmp_path / "surround.wav"
    sf.write(src, samples, 48000, subtype="PCM_16")
    wav.load_summary([[0.1, -0.2]], 48000, len(samples) / 48000, str(src))
    folder = tmp_path / "regions"
    wav.set_transfer_dir(str(folder))
    status = []
    wav.transferStatus.connect(status.append)
    drag = MagicMock()
    monkeypatch.setattr(waveform, "QDrag", lambda owner: drag)
    monkeypatch.setattr(waveform, "QApplication", MagicMock(mouseButtons=lambda: Qt.LeftButton))
    with monkeypatch.context() as released:
        released.setattr(waveform, "QApplication", MagicMock(mouseButtons=lambda: Qt.NoButton))
        wav._start_real_drag(61, 71)
        until(lambda: wav._transfer is None)
        drag.exec.assert_not_called()
        assert status[-1] == "Transfer cancelled" and not list(folder.iterdir())
    drag.exec.return_value = Qt.IgnoreAction
    wav._start_real_drag(61, 71)
    until(lambda: wav._transfer is None)
    assert status[-1] == "Transfer cancelled" and not list(folder.iterdir())
    drag.exec.return_value = Qt.CopyAction
    wav._start_real_drag(61, 71)
    until(lambda: wav._transfer is None)
    assert status[-1].startswith("Transferred")
    mime = drag.setMimeData.call_args.args[0]
    file = Path(mime.urls()[0].toLocalFile())
    assert np.array_equal(sf.read(file, dtype="int16")[0], samples[61:71])
    wav._start_real_drag(9, 8)
    until(lambda: wav._transfer is None)
    assert status[-1].startswith("Transfer failed")
    assert list(folder.iterdir()) == [file]
    job = RegionTransfer("", "buffer", samples, 48000, folder, 0, 5, frames=len(samples))
    monkeypatch.setattr(sf, "write", MagicMock(side_effect=OSError(errno.ENOSPC, "full", str(folder))))
    job.run()
    assert "Free space" in job.error and str(folder) not in job.error and list(folder.iterdir()) == [file]


def test_volume_readout_floats_only_during_adjustment(window):
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QWheelEvent

    slider = window.volSld
    popup = window.volLabel
    slider.setFocus()
    QTest.mouseMove(slider, slider.rect().center())
    QApplication.processEvents()
    assert not popup.isVisible()
    before = slider.geometry()
    QTest.mousePress(slider, Qt.LeftButton, pos=slider.rect().center())
    assert slider.isSliderDown() and popup.isVisible()
    assert not popup.timer.isActive()
    end = QPoint(slider.width() // 4, slider.rect().center().y())
    QTest.mouseMove(slider, end)
    QApplication.processEvents()
    assert popup.text() == f"{slider.value()}%" and slider.geometry() == before
    origin = slider.mapTo(popup.parentWidget(), QPoint())
    assert popup.geometry().bottom() < origin.y()
    assert abs(popup.geometry().center().x() - origin.x() - slider.rect().center().x()) <= 1
    QTest.mouseRelease(slider, Qt.LeftButton, pos=end)
    until(popup.isHidden)
    assert slider.geometry() == before

    QTest.keyClick(slider, Qt.Key_Home)
    assert popup.isVisible() and popup.text() == "0%" and window.player.vol == 0
    wheel = QWheelEvent(
        end, slider.mapToGlobal(end), QPoint(), QPoint(0, 120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False
    )
    QApplication.sendEvent(slider, wheel)
    assert slider.value() > 0 and popup.text() == f"{slider.value()}%"
    assert popup.timer.isActive() and slider.hasFocus()
    QTest.mouseDClick(slider, Qt.LeftButton)
    assert popup.text() == "100%" and window.player.vol == 1
    until(popup.isHidden)


def test_preview_exact_playback_and_controls(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    w = window
    player = w.player
    path = tmp_path / "short.wav"
    data = np.linspace(-0.8, 0.8, 48000, dtype=np.float32)
    sf.write(path, data, 48000, subtype="FLOAT")
    monkeypatch.setattr(player, "_ensure_stream", lambda: True)
    player._output_ch = 1
    player._output_sr = 48000
    assert player.load(str(path))
    w.wav.load_summary([[0.8, -0.8]], 48000, 1, str(path))
    w.tbl.setFocus()
    # The old fraction -> int conversion starts one sample too early here.
    a = next(i for i in range(10000) if int(i / 48000 * 48000) < i)
    w.wav.select_frames(a, a + 11)
    w._space_toggle()
    until(lambda: player._ring_frames == 11)
    out = np.empty((20, 1), np.float32)
    player._callback(out, len(out), None, None)
    assert np.array_equal(out[:11, 0], data[a : a + 11]) and not out[11:].any()
    assert player.current_frame == a + 11
    w._stop()
    assert player.current_frame == a
    w.volSld.setValue(42)
    w.spdSld.setValue(135)
    assert w.volLabel.text() == "42%" and player.vol == 0.42
    assert w.spdLabel.text() == "135%" and player.speed == 1.35
    w.bVolume.click()
    w.bSpeed.click()
    assert player.speed == player.vol == 1 and w.spdLabel.text() == w.volLabel.text() == "100%"
    assert w.lInfo.isHidden() and w.lPos.isHidden() and w.lDur.isHidden()
    for control in (w.spdSld, w.spdLabel, w.pitchLabel, w.bSteps, w.bResetTransport):
        assert control.isVisible()
        assert control.mapTo(w, control.rect().bottomLeft()).y() < w.wav.mapTo(w, w.wav.rect().topLeft()).y()
    for control in (w.bVolume, w.volSld):
        assert control.isVisible()
        assert control.mapTo(w, control.rect().topLeft()).y() > w.wav.mapTo(w, w.wav.rect().bottomLeft()).y()


@pytest.mark.parametrize("consumed", [0, 137, 8192])
def test_cached_first_block_precedes_open_and_continues_exactly(window, tmp_path, monkeypatch, consumed):
    from threading import Event

    import numpy as np
    import soundfile as sf

    data = np.linspace(-0.9, 0.9, 30000, dtype=np.float32).reshape(-1, 2)
    file = tmp_path / "cached.wav"
    sf.write(file, data, 48000, subtype="FLOAT")
    player = window.player
    monkeypatch.setattr(player, "_ensure_stream", lambda: True)
    player._output_ch = 2
    player._output_sr = 48000
    assert player.load(str(file), cached_data=(data[:12000], 48000))
    original = sf.SoundFile
    opening, release = Event(), Event()
    output = np.empty_like(data)

    def delayed_open(path):
        opening.set()
        assert release.wait(5)
        return original(path)

    monkeypatch.setattr(sf, "SoundFile", delayed_open)
    try:
        # Hold the condition until the first callback to force the feeder to
        # observe a partially or fully consumed cache on its first iteration.
        with player._condition:
            assert player.play(0) and player._ring_frames == 8192
            player._callback(output[:consumed], consumed, None, None)
        assert opening.wait(3)
        player._callback(output[consumed:8192], 8192 - consumed, None, None)
        assert player.current_frame == 8192
        assert np.array_equal(output[:8192], data[:8192])
    finally:
        release.set()
    until(lambda: player._eof_generation == player._generation)
    player._callback(output[8192:], len(data) - 8192, None, None)
    assert np.array_equal(output, data)
    assert player.current_frame == len(data)


@pytest.mark.parametrize("overwrite", ["before_load", "before_manual_play", "before_replay"])
def test_unchanged_format_replacement_never_splices_cached_audio(window, tmp_path, monkeypatch, app_module, overwrite):
    import os

    import numpy as np
    import soundfile as sf

    from soundexplorer_core.monitor import Monitor

    wait_results(window, 0)
    path = tmp_path / "rerender.wav"
    fp = str(path)
    old = np.full((4096, 2), 0.125, np.float32)
    new = np.full_like(old, -0.25)
    sf.write(path, old, 48000, subtype="FLOAT")
    st = path.stat()
    source = (st.st_size, st.st_mtime_ns)
    window.db.upsert(dict(sample(path), ch=2, size=st.st_size, mtime_ns=st.st_mtime_ns, integrated_lufs=-20))
    player = window.player
    monkeypatch.setattr(player, "_ensure_stream", lambda: True)
    monkeypatch.setattr(window, "_start_fast_waveform", lambda *_: None)
    monkeypatch.setattr(window, "_start_wf_analysis", lambda *_: None)
    player._output_sr, player._output_ch, player.vol = 48000, 2, 1.0
    player.configure_monitor(Monitor())
    worker = app_module.AnalysisCoordinator(window.db.path, settings={"enable_gpu_analysis": False})
    window._work.analysis = worker
    worker.headReady.connect(window._cache_scanned_head)
    worker.run()
    window._work.analysis = None
    assert np.array_equal(window._audio_cache.get(fp, source=source)[0], old)
    window._analysis_cache[fp] = {"_source": source, "colors": [(10, 20, 30)]}

    def rerender():
        sf.write(path, new, 48000, subtype="FLOAT")
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        assert path.stat().st_size == st.st_size

    def output():
        block = np.empty_like(old)
        for start in range(0, len(block), 512):
            until(lambda: player._ring_frames >= 512)
            player._callback(block[start:start + 512], 512, None, None)
        until(lambda: player._eof_generation == player._generation)
        player._callback(np.empty((1, 2), np.float32), 1, None, None)
        return block

    if overwrite == "before_load":
        rerender()
    window._audition.play_source(fp, window.db.path, autoplay=overwrite != "before_manual_play")
    until(lambda: window._prepared is not None and window._prepared.path == fp)
    if overwrite == "before_load":
        assert not window._prepared.peaks and "colors" not in window._prepared.analysis
        assert player.levels == (None, None)
        window._work.analysis = worker
        worker.colorsReady.connect(window._on_wf_colors)
        worker.detailReady.connect(window._cache_scanned_waveform)
        worker.colorsReady.emit(fp, [(80, 90, 95)], source)
        worker.detailReady.emit(fp, [[0.2, -0.2]], source)
        window._work.analysis = None
        assert not {"colors", "waveform"}.intersection(window._analysis_cache[fp])
    else:
        if overwrite == "before_replay":
            assert np.array_equal(output(), old)
        rerender()
        window._play_from(0)
    assert np.array_equal(output(), new)


def test_cached_short_range_and_incompatible_headers(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    data = np.linspace(-0.9, 0.9, 400, dtype=np.float32).reshape(-1, 2)
    file = tmp_path / "region.wav"
    sf.write(file, data, 48000, subtype="FLOAT")
    player = window.player
    monkeypatch.setattr(player, "_ensure_stream", lambda: True)
    player._output_ch = 2
    player._output_sr = 48000
    for head, rate in [(data[:, :1], 48000), (data, 44100), (np.tile(data, (2, 1)), 48000)]:
        assert player.load(str(file), cached_data=(head, rate)) and player.data is None
    assert player.load(str(file), cached_data=(data, 48000))
    opened = MagicMock(side_effect=OSError("must not open"))
    monkeypatch.setattr(sf, "SoundFile", opened)
    player.set_range(0, 17)
    assert player.play(0)
    until(lambda: player._eof_generation == player._generation)
    output = np.empty_like(data)
    player._callback(output, len(output), None, None)
    assert np.array_equal(output[:17], data[:17]) and not output[17:].any()
    assert player.current_frame == 17 and not player.playing
    opened.assert_not_called()


def test_pause_releases_streaming_source_and_resume_skips_cached_start(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    data = np.linspace(-0.7, 0.7, 48000, dtype=np.float32).reshape(-1, 1)
    path = tmp_path / "resume.wav"
    sf.write(path, data, 48000, subtype="FLOAT")
    player = window.player
    monkeypatch.setattr(player, "_ensure_stream", lambda: True)
    player._output_ch = 1
    player._output_sr = 48000
    assert player.load(str(path), cached_data=(data[:12000], 48000))
    original = sf.SoundFile
    sources = []

    def tracked(path):
        sources.append(original(path))
        return sources[-1]

    monkeypatch.setattr(sf, "SoundFile", tracked)
    assert player.play(0)
    until(lambda: player._ring_frames >= 24000)
    assert len(sources) == 1 and not sources[0].closed
    output = np.empty((256, 1), dtype=np.float32)
    player._callback(output, len(output), None, None)
    player.pause()
    until(lambda: sources[0].closed)
    assert player.play()
    until(lambda: player._ring_frames >= 24000)
    player._callback(output, len(output), None, None)
    assert np.array_equal(output, data[256:512])
    player.stop()
    until(lambda: sources[-1].closed)


def test_spotting_persists_two_regions_and_exports(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf
    from PySide6.QtCore import QTimer

    from soundexplorer_core.studio import Studio
    from soundexplorer_ui.delivery import ExportDialog
    from soundexplorer_ui.spotting import add_picks, import_events, show_picks

    wait_results(window, 0)
    file = tmp_path / "series.wav"
    data = np.zeros((48000, 2), dtype="float32")
    data[2400:7200, 0] = 0.2
    data[24000:33600, 1] = -0.35
    sf.write(file, data, 48000, subtype="FLOAT")
    window.db.upsert(sample(file))
    window._refresh()
    wait_results(window, 1)
    monkeypatch.setattr(window.player, "_ensure_stream", lambda: True)
    window.player._output_sr, window.player._output_ch = 48000, 2
    window._settings["auto_play"] = False
    window.tbl.setCurrentCell(0, COL_FILENAME)
    window._request_preview(False, 0)
    until(lambda: window._loaded_fp == str(file))
    import_events(window)
    assert len(window.picks.rows) == 2
    window.picks.duration[1].setValue(0.15)
    assert window.picks.rows[0]["start"] == 2400 and len(window.picks.rows) == 1
    window.picks.duration[1].setValue(0)
    # Both commands now use the active destination. Switch to an existing legacy bin.
    window.picks.bins.setCurrentIndex(window.picks.bins.findData("Spotting Bin"))
    for start, end in [(2400, 7200), (24000, 33600)]:
        window.wav.select_frames(start, end)
        add_picks(window)
    show_picks(window)
    assert [i["start"] for i in window.picks.rows] == [2400, 24000]
    window.picks.table.selectRow(1)
    window.picks.move(-1)
    assert [i["start"] for i in Studio(window.coldb.conn).picks("Spotting Bin")] == [24000, 2400]
    window.picks.table.clearSelection()

    def export():
        d = QApplication.activeModalWidget()
        assert isinstance(d, ExportDialog)
        d.preset.setCurrentText("Game SFX")
        d.folder.setText(str(tmp_path / "out"))
        d.accept()

    QTimer.singleShot(10, export)
    window.picks.export()
    # Labels now include an automatic take number. The export index follows bin order.
    files = sorted((tmp_path / "out").glob("*.wav"), key=lambda p: p.stem.rsplit("_", 1)[-1])
    assert [sf.info(p).frames for p in files] == [9600, 4800]
    assert all(sf.info(p).channels == 1 and sf.info(p).subtype == "PCM_24" for p in files)
    assert all(row["status"] == "Transferred" for row in window.picks.rows)
    assert window.coldb.conn.execute("SELECT COUNT(*) FROM usage_log WHERE action='Export'").fetchone()[0] == 2
    window.picks.close()


def test_reference_buttons_capture_switch_clear_and_replace(window, tmp_path, monkeypatch):
    import wave

    from PySide6.QtCore import QTimer

    w = window
    wait_results(w, 0)
    paths = [tmp_path / name for name in ("a.wav", "b.wav", "c.wav")]
    for i, path in enumerate(paths):
        with wave.open(str(path), "wb") as file:
            file.setparams((1, 2, 48000, 0, "NONE", ""))
            file.writeframes(bytes(2 * (48000 + i)))
    originals = [path.read_bytes() for path in paths]
    w.db.upsert_many(sample(path) for path in paths)
    w._refresh()
    wait_results(w, 3)
    monkeypatch.setattr(w.player, "_ensure_stream", lambda: True)
    w.player._output_sr, w.player._output_ch = 48000, 1
    w._settings["auto_play"] = False
    a, b = w.reference_buttons.values()
    for ref in (a, b):
        assert ref.isVisible() and not ref.property("assigned") and ref.clear_button.isHidden()
    a.click()
    assert a.reference is None
    w.tbl.setCurrentCell(0, COL_FILENAME)
    until(lambda: w._loaded_fp == str(paths[0]))
    w.wav.select_frames(500, 16000)
    QTest.mouseClick(a, Qt.LeftButton)
    assert a.property("assigned") and a.clear_button.isVisible() and not w.player.playing
    w.tbl.setCurrentCell(1, COL_FILENAME)
    assert w._preview.pending
    QTest.mouseClick(b, Qt.LeftButton)
    assert b.property("assigned") and b.reference.path == str(paths[1])
    assert QApplication.activePopupWidget() is None

    def playing(i):
        return w.player.playing and not w._preview.pending and w._loaded_fp == str(paths[i])

    a.click()
    until(lambda: playing(0))
    assert w.wav.timeline.selection == (500, 16000)
    b.click()
    until(lambda: playing(1))
    assert w.player.frames == 48001
    for ref in (a, b, a):
        QTest.mouseClick(ref, Qt.LeftButton)
    until(lambda: playing(0))
    assert w.tbl.get_selected_paths() == [str(paths[0])]
    assert a.isEnabled() and b.isEnabled()
    generation = w._preview.generation
    QTest.mouseClick(a.clear_button, Qt.LeftButton)
    assert not a.property("assigned") and a.clear_button.isHidden() and b.property("assigned")
    assert a.reference is None and b.reference is not None
    assert generation == w._preview.generation and playing(0)
    w.tbl.setCurrentCell(2, COL_FILENAME)
    a.click()
    assert a.reference.path == str(paths[2])
    a.click()
    until(lambda: playing(2))

    def set_from_menu(row, slot):
        def choose():
            menu = QApplication.activePopupWidget()
            for action in menu.actions():
                if action.text() == "Set " + slot:
                    QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(action).center())
                    return
            menu.close()

        QTimer.singleShot(0, choose)
        w.tbl.customContextMenuRequested.emit(w.tbl.visualRect(w.tbl.model().index(row, COL_FILENAME)).center())
        assert w.reference_buttons[slot].reference.path == str(paths[row])

    w.tbl.selectAll()
    set_from_menu(1, "A")
    set_from_menu(0, "B")
    a.click()
    until(lambda: playing(1))
    b.click()
    until(lambda: playing(0))
    QTest.mouseClick(b.clear_button, Qt.LeftButton)
    assert b.reference is None and a.reference.path == str(paths[1])
    assert [path.read_bytes() for path in paths] == originals


def test_wave_channel_buttons_center_audio_and_keep_clip_processing(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    w = window
    w.resize(1440, 850)
    wait_results(w, 0)
    samples = np.column_stack((np.linspace(-0.5, 0.5, 24000), np.linspace(0.2, 0.1, 24000))).astype("float32")
    paths = [tmp_path / "a.wav", tmp_path / "b.wav"]
    for path in paths:
        sf.write(path, samples, 48000, subtype="FLOAT")
        w.db.upsert(dict(sample(path, 0.5), ch=2))
    monkeypatch.setattr(w.player, "_ensure_stream", lambda: True)
    w.player._output_sr, w.player._output_ch = 48000, 2
    w._settings["auto_play"] = False
    w._refresh()
    wait_results(w, 2)
    # A full-length mono summary from an older cache must still acquire stereo controls.
    w._analysis_cache[str(paths[0])] = {"waveform": [[0.5, -0.5]] * 2400}
    w.tbl.setCurrentCell(0, COL_FILENAME)
    left, right = w.wav.channel_buttons
    until(lambda: w.player.ok and left.isVisible() and right.isVisible())
    assert [w.eq.monitor.itemText(i) for i in range(w.eq.monitor.count())] == [
        "Auto", "Stereo mix", "First pair", "Mono", "Mid", "Side", "Decode M/S", "Ambisonics ACN"
    ]
    w.wav.select_frames(300, 19000)
    take = w._audition.current_take()
    assert w.player.play(300)

    def check_output(expected):
        at = w.player.current_frame
        until(lambda: w.player._ring_frames >= 256)
        out = np.empty((256, 2), np.float32)
        w.player._callback(out, 256, None, None)
        np.testing.assert_allclose(out, expected[at:at + 256], atol=1e-6)

    check_output(samples)
    frame = w.player.current_frame
    QTest.mouseClick(left, Qt.LeftButton)
    assert left.isChecked() and not right.isChecked() and w.player.current_frame == frame
    check_output(samples[:, [1, 1]])
    QTest.mouseClick(right, Qt.LeftButton)
    assert right.isChecked() and not left.isChecked()
    check_output(samples[:, [0, 0]])
    QTest.mouseClick(right, Qt.LeftButton)
    check_output(samples)
    w.eq.monitor.setCurrentText("Side")
    check_output(np.repeat((samples[:, :1] - samples[:, 1:]) / 2, 2, axis=1))
    left.click()
    check_output(samples[:, [1, 1]])
    assert w.wav.timeline.selection == (300, 19000)
    assert w._audition.current_take()["processing"] == take["processing"]
    w.eq.monitor.setCurrentText("Auto")
    take["processing"]["channel"] = 1
    w._audition.play_take(take)
    until(lambda: not w._preview.pending and w.player.playing and left.isVisible())
    assert not left.isChecked() and not w.player.options.mute
    check_output(samples[:, [0, 0]])
    left.click()
    check_output(samples[:, [1, 1]])
    assert w.wav.processing.channel == 1 and w._audition.current_take()["processing"]["channel"] == 1
    w.tbl.setCurrentCell(1, COL_FILENAME)
    until(lambda: w._loaded_fp == str(paths[1]) and not w._preview.pending)
    assert w.player.processing.channel == 0 and not w.player.options.mute
    assert not left.isChecked() and not right.isChecked()
    w.wav.load(samples[:, 0], 48000, 0.5)
    assert not left.isVisible() and not right.isVisible()


def test_random_context_menu_keeps_checks_and_disabled_actions(window, monkeypatch):
    from PySide6.QtWidgets import QMenu

    class Menu(QMenu):
        def exec(self, pos):
            commands = [a for a in self.actions() if not a.isSeparator()]
            assert all(not a.icon().isNull() for a in commands)
            assert [a.text() for a in commands if a.isChecked()] == ["Random file", "Avoid last pick"]
            actions = {a.text(): a for a in commands}
            assert not actions["Random take"].isEnabled()
            assert not actions["Restore original"].isEnabled()
            actions["Shuffle without repeats"].trigger()

    monkeypatch.setattr("soundexplorer_ui.randomizer.QMenu", Menu)
    window._settings["random_shuffle"] = False
    window.randomizer.menu()
    assert window.randomizer.shuffle and window.randomizer.target == "file"


def test_random_plays_only_current_search_results(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    w = window
    wait_results(w, 0)
    w._settings["auto_play"] = False
    w.bRandom.click()
    assert not w.player.playing and not w._preview.pending
    paths = [tmp_path / name for name in ("metal one.wav", "metal two.wav", "wood.wav")]
    for path in paths:
        sf.write(path, np.zeros(4800), 48000)
        w.db.upsert(sample(path))
    monkeypatch.setattr(w.player, "_ensure_stream", lambda: True)
    w.player._output_sr, w.player._output_ch = 48000, 2
    w.inp.setText("metal")
    w._on_search_committed("metal")
    wait_results(w, 2)
    w.tbl.setCurrentCell(0, COL_FILENAME)
    until(lambda: w._loaded_fp == str(paths[0]))
    for path in (paths[1], paths[0]):
        QTest.mouseClick(w.bRandom, Qt.LeftButton)
        until(lambda: w.player.playing and w._loaded_fp == str(path))
        assert w.tbl.get_selected_paths() == [str(path)]
    w.inp.setText("wood")
    w._on_search_committed("wood")
    wait_results(w, 1)
    w.bRandom.click()
    until(lambda: w.player.playing and w._loaded_fp == str(paths[2]))


def test_settings_apply_without_closing_then_cancel(window, app_module, monkeypatch, tmp_path):
    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])

    def change(dialog):
        dialog.resize(690, 440)
        dialog.show()
        QApplication.processEvents()
        dialog.matchTarget.setValue(-15)
        dialog.apply_button.setFocus()
        QTest.keyClick(dialog.apply_button, Qt.Key_Return)
        assert dialog.isVisible() and dialog.nav.currentItem().text() == "Playback"
        assert window.player.options.target == app_module.load_config()["match_target"] == -15
        assert dialog.message.text() == "Settings saved"
        assert dialog.buttons.rect().contains(dialog.apply_button.geometry())
        dialog.matchTarget.setValue(-18)
        dialog.leDB.setText(str(tmp_path / "missing"))
        dialog.apply_button.click()
        assert "writable" in dialog.message.text() and window.player.options.target == -15
        dialog.leDB.clear()
        persist = dialog.persist
        dialog.persist = lambda _: False
        dialog.apply_button.click()
        assert "Could not save" in dialog.message.text() and window.player.options.target == -15
        dialog.persist = persist
        dialog.leTR.setText(str(tmp_path))
        dialog.apply_button.click()
        assert dialog.current_transfer.toolTip() == str(tmp_path)
        assert dialog.isVisible() and window.player.options.target == -18
        dialog.matchTarget.setValue(-12)
        dialog.reject()
        return dialog.result()

    monkeypatch.setattr(app_module.SettingsDialog, "exec", change)
    window._open_settings(page="Playback")
    assert window.player.options.target == window._settings["match_target"] == -18
    assert app_module.load_config()["match_target"] == -18


def test_monitor_settings_saved_only_on_accept(window, app_module, monkeypatch):
    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    assert not window.player.options.match and "audition" not in window.commandShortcuts
    assert not hasattr(window, "bAudition")
    window.bMatch.click()
    window.bReverse.click()

    def change(dialog):
        assert dialog.matchTarget.value() == -20 and not dialog.includeLfe.isChecked()
        dialog.matchTarget.setValue(-15.5)
        dialog.includeLfe.setChecked(True)
        if save:
            dialog.accept()
        else:
            dialog.reject()
        return dialog.result()

    monkeypatch.setattr(app_module.SettingsDialog, "exec", change)
    for save in (False, True):
        window._open_settings(page="Playback")
        options = window.player.options
        assert options.lfe == save and options.target == (-15.5 if save else -20)
        assert options.match and options.reverse
    # Exercise the saved configuration before closing (close persists the
    # live Match toggle). Two workspaces must not write the same databases.
    from dataclasses import replace

    paths = app_module.RUNTIME_PATHS
    monkeypatch.setattr(app_module, "RUNTIME_PATHS", replace(paths, data=paths.data.parent / "monitor-check"))
    reopened = app_module.MainWindow()
    try:
        assert reopened.player.options.target == -15.5 and reopened.player.options.lfe
        assert not reopened.player.options.match
    finally:
        reopened.close()


def test_monitor_routes_reverse_and_compare(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    from soundexplorer_core.monitor import Monitor, monitor_channels
    from soundexplorer_ui.analyzer import AnalyzerDialog

    wait_results(window, 0)
    center = np.eye(6, dtype=np.float32)
    mix = monitor_channels(center, 2, Monitor())
    assert mix[2, 0] == mix[2, 1] > 0 and mix[3, 0] == mix[3, 1] == 0
    assert monitor_channels(center, 2, Monitor(lfe=True))[3, 0] > 0
    assert np.array_equal(monitor_channels(center, 2, Monitor(solo=4))[:, 0], center[:, 3])
    assert np.array_equal(monitor_channels(center, 2, Monitor(route="Custom pair", left=3, right=5)), center[:, [2, 4]])
    assert monitor_channels(center, 2, Monitor(mute=(3,)))[2].sum() == 0
    rate = 48000
    file = tmp_path / "take.wav"
    data = np.linspace(-0.4, 0.4, 20000, dtype=np.float32)
    sf.write(file, data, rate, subtype="FLOAT")
    player = window.player
    monkeypatch.setattr(player, "_ensure_stream", lambda: True)
    player._output_sr, player._output_ch = rate, 1
    player.load(str(file))
    player.set_range(147, 16005)
    player.configure_monitor(Monitor(reverse=True))
    player.play(147)
    output = np.empty((15858, 1), np.float32)
    for start in range(0, len(output), 500):
        block = output[start:start + 500]
        until(lambda: player._ring_frames >= len(block))
        player._callback(block, len(block), None, None)
    assert np.array_equal(output[:, 0], data[147:16005][::-1])
    player.stop()
    player.configure_monitor(Monitor(length=0.05, match=True))
    player.play(147)
    until(lambda: player._eof_generation == player._generation)
    assert player._ring_frames == 2400
    player._callback(output[:2400], 2400, None, None)
    assert np.sqrt(np.mean(output[:2400] ** 2)) == pytest.approx(0.1, abs=1e-4)
    player.stop()
    window.db.upsert(sample(file))
    window._refresh()
    wait_results(window, 1)
    window._settings["auto_play"] = False
    window.tbl.setCurrentCell(0, COL_FILENAME)
    window._request_preview(False, 0)
    until(lambda: window._loaded_fp == str(file))
    window.pitchLabel.setText("-12")
    window.pitchLabel.commit()
    assert player.speed == 0.5
    window.wav.select_frames(250, 2000)
    take = window._audition.current_take()
    window.bResetTransport.click()
    window.wav.clear_selection()
    window._audition.play_take(take, autoplay=False)
    until(lambda: window.wav.timeline.selection == (250, 2000))
    assert player.speed == 0.5
    inspector = AnalyzerDialog(str(file), window, (250, 2000))
    until(lambda: hasattr(inspector, "axes"))
    assert inspector.axes[:2] == (250 / rate, 2000 / rate)
    assert inspector.spectrum.pixmap().width() == 1024
    inspector.reject()


def test_short_loop_resampling_and_replacing_selection(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    player = window.player
    source = tmp_path / "loop.wav"
    samples = np.r_[np.full(11, 0.8), np.full(200, -0.4)]
    sf.write(source, samples, 48000, subtype="FLOAT")
    monkeypatch.setattr(player, "_ensure_stream", lambda: True)
    player._output_ch = 1
    player._output_sr = 44100
    assert player.load(str(source))
    player.loop = True
    player.set_range(0, 11)
    assert player.play(0)
    until(lambda: player._ring_frames >= 1024)
    out = np.empty((1024, 1), np.float32)
    player._callback(out, len(out), None, None)
    assert out[500:].mean() == pytest.approx(0.8, abs=0.001)
    assert 0 <= player.current_frame < 11
    player.set_range(50, 100)
    until(lambda: player._ring_frames >= 1024)
    player._callback(out, len(out), None, None)
    assert out[500:].mean() == pytest.approx(-0.4, abs=0.001)
    assert 50 <= player.current_frame < 100
    player.stop()


def test_legacy_file_table_keeps_customized_widths(window):
    from soundexplorer_ui.results import COL_COVER, PERSONAL_COLUMNS

    saved = window._gather_layout()
    saved.pop("header")
    added = (*PERSONAL_COLUMNS, COL_COVER)
    saved["columns"] = [col for col in saved["columns"] if col["logical"] not in added]
    saved["hidden_columns"] = []
    for col in saved["columns"]:
        if col["logical"] == COL_FILENAME:
            col["width"] = 271
    assert window._apply_layout(saved)
    assert window.tbl.columnWidth(COL_FILENAME) == 271
    assert all(window.tbl.isColumnHidden(column) for column in added)
    for column in added:
        window.tbl.setColumnHidden(column, False)
        assert window.tbl.columnWidth(column) > 0


def test_file_context_menu_icons_grouping_and_navigation(window, app_module, monkeypatch):
    from PySide6.QtWidgets import QMenu

    from soundexplorer_ui.results import TableSelection

    class Menu(QMenu):
        def exec(self, pos):
            self.popup(pos)
            try:
                QApplication.processEvents()
                headings = [a for a in self.actions() if a.isSeparator()]
                assert [a.text() for a in headings] == [
                    "Reference", "Organize", "Clips", "Output", "Create", "Similarity search", "Locate",
                ]
                assert all(not a.isEnabled() and a.defaultWidget().isVisible() for a in headings)
                commands = [a for a in self.actions() if not a.isSeparator()]
                assert all(not a.icon().isNull() for a in commands)
                labels = [a.text() for a in commands]
                assert "Add clip\tCtrl+B" in labels and "Search by Similarity\tShift+F" in labels
                assert labels[labels.index("Add to Collection") + 1] == "Remove from Collection"
                assert len({self.actionGeometry(a).left() for a in commands}) == 1
                QTest.keyClick(self, Qt.Key_Home)
                assert self.activeAction() is commands[0]
                QTest.keyClick(self, Qt.Key_Down)
                QTest.keyClick(self, Qt.Key_Down)
                assert self.activeAction().text() == "Edit Metadata …"
                QTest.keyClick(self, Qt.Key_End)
                last = next(a for a in reversed(commands) if a.isEnabled())
                assert self.activeAction() is last and self.rect().contains(self.actionGeometry(last))
                return last
            finally:
                self.close()

    wait_results(window, 0)
    file = rows(1)[0]
    path = file["path"]
    window.tbl.set_rows([file], TableSelection((path,), path))
    window._collection_filter = 1
    show = MagicMock()
    monkeypatch.setattr(window, "_show_in_folder_tree", show)
    monkeypatch.setattr(app_module, "QMenu", Menu)
    window._tbl_ctx(window.tbl.visualRect(window.tbl.model().index(0, COL_FILENAME)).center())
    show.assert_called_once_with(path)


@pytest.mark.parametrize("cover", [False, True])
def test_show_in_library_from_mixed_search(window, tmp_path, monkeypatch, app_module, cover):
    import numpy as np
    import soundfile as sf
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QMenu

    w = window
    w.resize(1340, 784)
    wait_results(w, 0)
    w._settings["auto_play"] = False
    monkeypatch.setattr(app_module.sd, "OutputStream", MagicMock())
    monkeypatch.setattr(app_module.sd, "query_devices", lambda *a, **kw: dict(max_output_channels=2, default_samplerate=48000))
    other = w.dbmgr.create("Source")
    target = tmp_path / "Z metal hit.wav"
    sf.write(target, np.zeros(3840), 48000)
    # The metadata label is intentionally different from the owning database.
    other.upsert(dict(sample(target), library="Artwork"))
    other.upsert_many([sample(tmp_path / f"Drum {i}.wav") for i in range(640)])
    other.conn.close()
    w.db.upsert(sample(tmp_path / "A metal hit.wav"))
    w._populate_lib_list()
    w._add_tab("Mixed", library_scope=(), search_text="metal")
    wait_results(w, 2)
    table = w.tbl
    row = table.model().position(str(target))
    if cover:
        image = QImage(96, 96, QImage.Format_RGB32)
        image.fill(Qt.blue)
        artwork = str(tmp_path / "cover.png")
        assert image.save(artwork)
        w.infoPanel._covers["Artwork"] = artwork
        table.setCurrentCell(row, COL_FILENAME)
        until(lambda: w.infoPanel.path == str(target))
        assert w.infoPanel._cover_key == "Artwork"
        assert w.infoPanel.cover.isVisible()
        assert w.infoPanel.cover.toolTip() == "Show in Library"
        QTest.mouseClick(w.infoPanel.cover, Qt.LeftButton)
    else:
        class Menu(QMenu):
            def exec(self, pos):
                actions = {a.text(): a for a in self.actions()}
                assert "Show in Folder Tree" in actions
                assert actions["Show in Library"].isEnabled()
                return actions["Show in Library"]

        monkeypatch.setattr(app_module, "QMenu", Menu)
        table.selectAll()
        w._tbl_ctx(table.visualRect(table.model().index(row, COL_FILENAME)).center())
    wait_results(w, 641)
    assert w._lib_name == w.libList.currentItem().data(Qt.UserRole) == "Source"
    assert w._active_tab.library_scope is None and not w._folder_filter and not w.inp.text()
    assert table.get_selected_paths() == [str(target)]
    assert table.viewport().rect().intersects(table.visualRect(table.currentIndex()))
    assert w._tabs[-2].search_text == "metal" and w._tabs[-2].library_scope == ()


@pytest.mark.parametrize("mixed", [False, True])
def test_show_in_library_opens_owning_import_root(window, tmp_path, mixed, monkeypatch):
    w = window
    wait_results(w, 0)
    db = w.dbmgr.create("Imported") if mixed else w.db
    root = tmp_path / "Pack_1"
    sibling = tmp_path / "Pack_10"
    target = root / "Axe" / "Drop.wav"
    for folder in (tmp_path, root, sibling):
        db.add_scan_root(str(folder))
    db.upsert_many([sample(target), sample(root / "Sword" / "Hit.wav"), sample(sibling / "Other.wav")])
    if mixed:
        db.conn.close()
        w._populate_lib_list()
    w._add_tab("Filtered", library_scope=() if mixed else None, search_text="Drop")
    wait_results(w, 1)
    previews = []
    monkeypatch.setattr(w, "_request_preview", lambda play, *args, **kw: previews.append(play))
    w._show_in_library(str(target))
    wait_results(w, 2)
    until(lambda: w.folderTree.currentItem() is not None)
    folder = w.folderTree.currentItem()
    assert not folder.parent() and folder.data(0, Qt.UserRole) == str(root)
    assert w._folder_filter == w._active_tab.folder_filter == str(root)
    assert w._active_tab.library_scope is None and not w.inp.text()
    assert w.tbl.get_selected_paths() == [str(target)] and not any(previews)
    assert w._tabs[-2].search_text == "Drop"
    count = w.tabBar.count()
    w._show_in_library(str(target))
    assert w.tabBar.count() == count


def test_column_editor_from_regular_and_frozen_headers(window, app_module, monkeypatch):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QMenu

    opened = []

    class Menu(QMenu):
        def exec(self, pos):
            action, = self.actions()
            assert action.text() == "Edit columns…" and not action.icon().isNull()
            return action

    monkeypatch.setattr(app_module, "QMenu", Menu)
    monkeypatch.setattr(window, "_open_col_vis", lambda: opened.append(True))
    for view in (window.tbl, window.tbl.frozen):
        header = view.horizontalHeader()
        sort = header.sortIndicatorSection(), header.sortIndicatorOrder()
        header.customContextMenuRequested.emit(QPoint(12, 10))
        assert sort == (header.sortIndicatorSection(), header.sortIndicatorOrder())
    assert len(opened) == 2


def test_folder_tree_lazy_expansion_and_library_state(window, tmp_path):
    tree = window.folderTree
    until(lambda: tree.topLevelItemCount() == 1)
    window._settings["reduce_motion"] = True
    roots = [tmp_path / name for name in ("First", "Second")]
    counts = {str(root / f"Pack_{index:04}" / "Hits"): 2 for root in roots for index in range(600)}

    def visit(library):
        tree.begin_refresh(library)
        assert tree.populate(counts, list(map(str, roots)), "") == 2400
        return tree.topLevelItem(1)

    first = visit("A")
    assert first.childCount() == 0 and not first.isExpanded()
    assert not tree.topLevelItem(2).isExpanded()
    first.setExpanded(True)
    assert 0 < first.childCount() < 600
    other = visit("B")
    assert not other.isExpanded()
    tree.reveal(roots[1] / "Pack_0599" / "Hits")
    until(lambda: tree.currentItem() and tree.currentItem().text(0) == "Hits (2)")
    assert tree.topLevelItem(2).isExpanded()
    restored = visit("A")
    until(lambda: restored.childCount() == 600)
    assert restored.isExpanded() and not tree.topLevelItem(2).isExpanded()
    restored.setExpanded(False)
    visit("B")
    assert not visit("A").isExpanded()
    tree.begin_refresh("C")
    tree.populate({str(roots[0] / "A" / "B"): 1}, [str(roots[0])], "")
    assert not tree.topLevelItem(1).isExpanded()


def test_folder_only_and_recursive_collection_ignore_paging_and_search(window, app_module, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMenu

    from soundexplorer_core.storage import AudioFilters

    wait_results(window, 0)
    root = tmp_path / "Pack_25%!"
    loose = [root / "loose.wav", root / "loose2.wav"]
    nested = [root / "Hits" / f"Hit_{index}.wav" for index in range(2306)]
    outside = tmp_path / "PackX250!" / "elsewhere.wav"
    missing = root / "missing.wav"
    window.db.add_scan_root(str(root))
    window.db.upsert_many(sample(path) for path in loose + nested + [missing, outside])
    with window.db.conn:
        window.db.conn.execute("UPDATE files SET is_missing=1 WHERE path=?", (str(missing),))
    tree = window.folderTree
    window._update_folder_tree()
    until(lambda: tree.topLevelItemCount() == 3)
    item = tree.topLevelItem(1)
    point = tree.visualItemRect(item).center()

    def only(menu, *_):
        return next(action for action in menu.actions() if action.text() == "Show files in this folder only")

    class FolderMenu(app_module.QMenu):
        def exec(self, *_):
            return only(self)

    monkeypatch.setattr(app_module, "QMenu", FolderMenu)
    window._fld_ctx(point)
    wait_results(window, 2)
    assert {row["path"] for row in window.tbl.model().rows} == set(map(str, loose))
    assert window._filters.folder_only and AudioFilters.restore({"folder_only": True}) == window._filters
    window.inp.setText("loose2")
    window._refresh()
    wait_results(window, 1)
    cid, _ = window.coldb.create_collection("Pack")

    def collect(menu, *_):
        submenu = menu.findChild(QMenu, "contextMenu")
        assert submenu.title() == "Add to Collection"
        next(action for action in submenu.actions() if action.text() == "Pack").trigger()

    monkeypatch.setattr(FolderMenu, "exec", collect)
    window._fld_ctx(point)
    assert set(window.coldb.get_collection_paths(cid)) == set(map(str, loose + nested))
    window._fld_ctx(point)
    assert window.coldb.get_collection_count(cid) == 2308
    window.inp.clear()
    window._sb_folder(item, 0)
    wait_results(window, 2308)
    assert not window._filters.folder_only
    other = window.dbmgr.create("Other")
    other.upsert(sample(outside))
    other.conn.close()
    window._populate_lib_list()
    libraries = window.libList
    target = next(libraries.item(index) for index in range(libraries.count()) if libraries.item(index).data(Qt.UserRole) == "Other")
    window._lib_ctx(libraries.visualItemRect(target).center())
    assert set(window.coldb.get_collection_paths(cid)) == set(map(str, loose + nested + [outside]))


def test_indexed_collection_cancellation_rolls_back_new_collection(window, tmp_path):
    wait_results(window, 0)
    window.db.upsert_many(sample(tmp_path / f"clip_{index}.wav") for index in range(1400))
    checks = MagicMock(side_effect=[None, None, InterruptedError])
    with pytest.raises(InterruptedError):
        window.coldb.add_indexed_files(window.db.path, "", None, "Cancelled", checks)
    assert not window.coldb.list_collections()
    assert not window.coldb.conn.execute("SELECT 1 FROM collection_items").fetchone()


def test_add_folder_while_scanning_shows_queue_and_runs_once(window, tmp_path, monkeypatch):
    from threading import Event

    import numpy as np
    import soundfile as sf
    from PySide6.QtWidgets import QFileDialog

    from soundexplorer_services.workers import Scanner

    library = window.db.path
    first = tmp_path / "Samples"
    second = tmp_path / "NI Library"
    first.mkdir()
    nested = second / "Library" / "Samples" / "One Shots"
    nested.mkdir(parents=True)
    sf.write(nested / "Snare.wav", np.zeros(1200), 48000)
    sf.write(first / "Kick.wav", np.zeros(1200), 48000)
    started, gates = [], [Event(), Event()]
    run = Scanner.run

    def controlled(scanner):
        n = len(started)
        started.append(scanner.requested_roots)
        if n < len(gates):
            gates[n].wait(12)
        run(scanner)

    monkeypatch.setattr(Scanner, "run", controlled)
    repeated = str(second).swapcase() if sys.platform == "win32" else str(second)
    picked = iter([str(first), str(first), str(second), repeated, ""])
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: next(picked))
    tree = window.folderTree

    def labels():
        return [tree.topLevelItem(i).text(0) for i in range(tree.topLevelItemCount())]

    until(lambda: "All Files (0)" in labels())
    try:
        window.bAddFld.click()
        until(lambda: len(started) == 1)
        window.bAddFld.click()
        assert library not in window._work._scan_queue
        window.bAddFld.click()
        assert window._work._scan_queue[library].roots == (str(second),)
        assert any("NI Library" in s and "Queued" in s for s in labels()), labels()
        row = next(tree.topLevelItem(i) for i, s in enumerate(labels()) if "NI Library" in s)
        assert row.toolTip(0) == str(second)
        assert not row.flags() & Qt.ItemIsSelectable
        assert row.data(0, Qt.UserRole) is None
        assert any("Samples" in s and "Scanning" in s for s in labels())
        window.bAddFld.click()
        window.bAddFld.click()
        assert window._work._scan_queue[library].roots == (str(second),)
        assert sum("NI Library" in s for s in labels()) == 1
        assert window.db.live_count() == 0
        assert window._work.update_scan_requests()[library].count(str(second)) == 1
        window._update_folder_tree()
        until(lambda: "All Files (0)" in labels())
        assert any("NI Library" in s and "Queued" in s for s in labels())
        gates[0].set()
        until(lambda: len(started) == 2)
        until(lambda: any("NI Library" in s and "Scanning" in s for s in labels()))
        assert not any("Queued" in s for s in labels())
    finally:
        for gate in gates:
            gate.set()
        until(lambda: not window._work.scanning(library))
    until(lambda: "NI Library (1)" in labels())
    assert started == [(str(first),), (str(second),)]
    assert sorted(labels()) == ["All Files (2)", "NI Library (1)", "Samples (1)"]
    assert len(window.db.search("", str(second))) == 1


def test_folder_picker_preserves_library_scope_and_handles_cancel(window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    original = window._lib_name
    selected = tmp_path / "NI Library"
    selected.mkdir()
    window.dbmgr.create("Other").conn.close()
    window._populate_lib_list()
    monkeypatch.setattr(window._work, "_dispatch", lambda: None)
    picker = MagicMock(side_effect=["", str(selected)])
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", picker)

    def names():
        tree = window.folderTree
        return [tree.topLevelItem(i).text(0) for i in range(tree.topLevelItemCount())]

    window.bAddFld.click()
    assert not window._work._scan_queue
    window.bAddFld.click()
    until(lambda: any("NI Library" in s for s in names()))
    window._switch_lib("Other")
    until(lambda: "All Files (0)" in names())
    assert not any("NI Library" in s for s in names())
    window._switch_lib(original)
    until(lambda: "All Files (0)" in names())
    assert sum("NI Library" in s for s in names()) == 1


def test_folder_picker_survives_normal_close_and_recovers_directories_only(window, tmp_path, app_module, monkeypatch):
    import numpy as np
    import soundfile as sf
    from PySide6.QtWidgets import QFileDialog

    selected = tmp_path / "NI Library"
    nested = selected / "Kit"
    nested.mkdir(parents=True)
    single = tmp_path / "Standalone.wav"
    for file in (nested / "Drum.wav", single):
        sf.write(file, np.zeros(1200), 48000)
    monkeypatch.setattr(window._work, "_dispatch", lambda: None)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(selected))
    window.bAddFld.click()
    window._work.start_scan([str(single)])
    window.close()
    until(lambda: window._closed)
    reopened = app_module.MainWindow()
    reopened._work._cancel_first_paint()
    work = reopened._work
    seen = []
    sync = work.sync_folder_status

    def capture(**kwargs):
        sync(**kwargs)
        tree = reopened.folderTree
        seen.extend(tree.topLevelItem(i).text(0) for i in range(tree.topLevelItemCount()))

    monkeypatch.setattr(work, "sync_folder_status", capture)
    try:
        roots = reopened.db.incomplete_scan_candidates()
        assert set(roots) == {app_module.normalize_path(p) for p in (selected, single)}
        work.start_scan(roots, recovery=True)
        until(lambda: not work.scanning(reopened.db.path))
        assert any("Scanning" in label and "NI Library" in label for label in seen), seen
        assert not any("Standalone.wav" in label for label in seen)
        assert reopened.db.get_scan_roots() == [str(selected)]
        assert reopened.db.live_count() == 2
        assert not work._folder_adds
    finally:
        reopened.close()
        until(lambda: reopened._closed)


def test_folder_removal_preserves_other_roots_while_loading(window, tmp_path):
    tree = window.folderTree
    first, other = str(tmp_path / "One"), str(tmp_path / "Two")
    tree.populate({first: 5, other: 7}, [first, other], other)
    tree.discard_folder(first, other)
    tree.begin_refresh(window.db.path)
    assert tree.topLevelItemCount() == 2
    assert tree.topLevelItem(0).text(0) == "All Files (7)"
    assert tree.topLevelItem(1).data(0, Qt.UserRole) == other
    assert tree.currentItem() == tree.topLevelItem(1)


def test_folder_picker_empty_result_retains_registered_root(window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    selected = tmp_path / "Empty Kit"
    selected.mkdir()
    (selected / "list.txt").write_text("No audio")
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(selected))
    window.bAddFld.click()
    tree = window.folderTree
    until(lambda: not window._work.scanning(window.db.path))
    until(lambda: tree.topLevelItemCount() == 2 and tree.topLevelItem(1).text(0) == "Empty Kit (0)")
    assert tree.topLevelItem(1).data(0, Qt.UserRole) == str(selected)
    assert tree.topLevelItem(0).text(0) == "All Files (0)"
    monkeypatch.setattr(window._work, "_dispatch", lambda: None)
    window.bAddFld.click()
    assert tree.topLevelItemCount() == 2
    assert tree.topLevelItem(1).text(0) == "Queued · Empty Kit (0)"
    assert tree.topLevelItem(1).flags() & Qt.ItemIsSelectable


def test_folder_tree_keeps_empty_ancestors_and_filters_the_whole_branch(window, tmp_path):
    from PySide6.QtCore import QPoint

    window._settings["reduce_motion"] = True
    root = tmp_path / "SoundMorph"
    fire = root / "Authorized" / "SoundMorph - FIRE" / "1. FIRE"
    designed = fire / "1. FIRE - Designed"
    source = fire / "2. FIRE- Source Recordings"
    blasts = source / "Blasts"
    paths = [
        root / "overview.wav",
        designed / "design.wav",
        source / "raw.wav",
        blasts / "burst.wav",
        source / "Burning" / "embers.wav",
        tmp_path / "SoundMorph Extra" / "outside.wav",
    ]
    window.db.add_scan_root(str(root))
    window.db.upsert_many([sample(path) for path in paths])
    window._update_folder_tree()
    tree = window.folderTree
    until(lambda: tree.topLevelItemCount() == 3)
    assert tree.topLevelItem(0).text(0) == "All Files (6)"
    assert tree.topLevelItem(2).text(0) == "SoundMorph Extra (1)"
    item = tree.topLevelItem(1)
    assert item.text(0) == "SoundMorph (5)"
    for folder in (fire.parent.parent, fire.parent, fire):
        assert item.childCount() == 1 and item.isExpanded()
        item = item.child(0)
        assert item.text(0) == f"{folder.name} (4)"
        assert item.toolTip(0) == item.data(0, Qt.UserRole) == str(folder)
    assert item.childCount() == 2 and item.isExpanded()
    assert item.child(0).text(0) == "1. FIRE - Designed (1)"
    recordings = item.child(1)
    assert recordings.text(0) == "2. FIRE- Source Recordings (3)"
    assert [recordings.child(i).text(0) for i in range(2)] == ["Blasts (1)", "Burning (1)"]
    assert not recordings.isExpanded()
    tree.scrollToItem(recordings)
    rect = tree.visualItemRect(recordings)
    arrow = QPoint(rect.left() - tree.indentation() // 2, rect.center().y())
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=arrow)
    assert recordings.isExpanded() and not window._folder_filter

    for folder_item, expected in ((item, paths[1:5]), (recordings, paths[2:5]), (recordings.child(0), paths[3:4])):
        tree.scrollToItem(folder_item)
        QApplication.processEvents()
        rect = tree.visualItemRect(folder_item).intersected(tree.viewport().rect())
        QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=rect.center())
        wait_results(window, len(expected))
        assert {row["path"] for row in window.tbl.model().rows} == set(map(str, expected))
    assert window._folder_filter == str(blasts)
    window._update_folder_tree()
    until(lambda: tree.currentItem() is not None)
    current = tree.currentItem()
    assert current.data(0, Qt.UserRole) == str(blasts)
    while current.parent() is not None:
        current = current.parent()
        assert current.isExpanded()


def test_folder_tree_distinguishes_identical_names_and_reveals_collapsed_paths(window, tmp_path):
    root = tmp_path / "Cache"
    folders = [root / branch / "Material" / "Hits" for branch in ("A", "B")]
    window._folders_ready(window._folder_token, {str(folder): 3 for folder in folders}, [str(root)])
    parent = window.folderTree.topLevelItem(1)
    assert parent.text(0) == "Cache (6)" and parent.childCount() == 2
    for i, folder in enumerate(folders):
        branch = parent.child(i)
        assert branch.text(0) == f"{folder.parent.parent.name} (3)"
        assert branch.child(0).text(0) == "Material (3)"
        item = branch.child(0).child(0)
        assert item.text(0) == "Hits (3)"
        assert item.toolTip(0) == item.data(0, Qt.UserRole) == str(folder)
        branch.setExpanded(False)
    folders[1].mkdir(parents=True)
    file = folders[1] / "impact.wav"
    file.touch()
    window._show_in_folder_tree(str(file))
    assert window.folderTree.currentItem() is parent.child(1).child(0).child(0)
    assert not parent.child(0).isExpanded()
    assert parent.child(1).isExpanded() and parent.child(1).child(0).isExpanded()
    assert not window._folder_filter
    window._sb_folder(parent.child(0).child(0).child(0), 0)
    assert window._folder_filter == str(folders[0])


def test_folder_tree_nested_imports_count_once_and_keep_independent_expansion(window, tmp_path):
    root = tmp_path / "SFX"
    pack = root / "Authorized" / "Pack"
    hits = pack / "Metal" / "Hits"
    for path in (root, pack):
        window.db.add_scan_root(str(path))
    window.db.upsert_many([sample(root / "other.wav"), sample(pack / "dry.wav"), sample(hits / "hit.wav")])
    window._settings["reduce_motion"] = True
    window._update_folder_tree()
    tree = window.folderTree
    until(lambda: tree.topLevelItemCount() == 3)
    assert [tree.topLevelItem(i).text(0) for i in range(3)] == ["All Files (3)", "SFX (3)", "Pack (2)"]
    nested = tree.topLevelItem(1).child(0).child(0)
    assert nested.text(0) == "Pack (2)"
    nested.setExpanded(False)
    window._folder_filter = str(hits)
    window._update_folder_tree()
    until(lambda: tree.topLevelItemCount() == 3)
    assert not tree.topLevelItem(1).child(0).child(0).isExpanded()
    assert tree.currentItem() is tree.topLevelItem(2).child(0).child(0)
    assert tree.currentItem().text(0) == "Hits (1)"


def test_folder_tree_scrolls_deep_selection_into_a_narrow_sidebar(window, tmp_path):
    tree = window.folderTree
    until(lambda: tree.topLevelItemCount() == 1)
    window.hSplit.setSizes([190, 1150])
    leaf = tmp_path.joinpath(*(f"Part{i}" for i in range(22)))
    window._folder_filter = str(leaf)
    window._folders_ready(window._folder_token, {str(leaf): 7, str(tmp_path / "Other"): 3}, [str(tmp_path)])
    until(lambda: tree.horizontalScrollBar().value() > 0)
    rect = tree.visualItemRect(tree.currentItem())
    assert tree.currentItem().text(0) == "Part21 (7)"
    assert tree.viewport().rect().contains(rect.center())
    window._folder_filter = str(tmp_path)
    window._select_folder_filter()
    until(lambda: tree.horizontalScrollBar().value() == 0)
    assert tree.currentItem() is tree.topLevelItem(1)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows drive, UNC and case handling")
@pytest.mark.parametrize("root", ["Z:\\", r"\\server\share"])
def test_folder_tree_windows_drive_and_share_roots(window, root):
    base = Path(root) / "SoundMorph"
    child = base / "Authorized"
    counts = {str(child / "Fire"): 2, (child / "Water").as_posix().lower(): 3}
    window._folders_ready(window._folder_token, counts, [root])
    tree = window.folderTree
    assert tree.topLevelItemCount() == 2
    item = tree.topLevelItem(1)
    assert item.childCount() == 1
    assert item.child(0).text(0) == "SoundMorph (5)"
    branch = item.child(0).child(0)
    assert branch.text(0) == "Authorized (5)" and branch.childCount() == 2
    window._folder_filter = str(child / "WATER")
    window._select_folder_filter()
    assert tree.currentItem() is branch.child(1)


def test_folder_branch_is_neutral_when_selected_or_hovered(window, tmp_path):
    from soundexplorer_ui import theme

    wait_results(window, 0)
    window._settings.update(theme="graphite", reduce_motion=True)
    window._apply_theme()
    tree = window.folderTree
    until(lambda: tree.topLevelItemCount() == 1)
    window._folders_ready(window._folder_token, {str(tmp_path / "Close"): 3}, [str(tmp_path)])
    parent = tree.topLevelItem(1)
    child = parent.child(0)
    tree.setCurrentItem(parent)
    QApplication.processEvents()
    QTest.mouseMove(tree.viewport(), tree.visualItemRect(child).center())
    snapshot = tree.viewport().grab().toImage()
    scale = snapshot.devicePixelRatio()
    for item in (parent, child):
        rect = tree.visualItemRect(item)
        x = rect.left() - tree.indentation() // 2
        # Sample the gutter above the glyph, away from the row's rounded corners.
        y = rect.top() + 5
        assert snapshot.pixelColor(round(x * scale), round(y * scale)).name() == theme.colors.surface
        assert snapshot.pixelColor(round(rect.center().x() * scale), round(y * scale)).name() != theme.colors.surface


def test_library_cover_visibility_fallback_and_manual_selection(window, app_module, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from PySide6.QtGui import QColor, QImage
    from PySide6.QtWidgets import QDialog, QFileDialog

    from soundexplorer_ui.results import COL_COVER

    table = window.tbl
    assert table.isColumnHidden(COL_COVER)
    folder = tmp_path / "doors"
    folder.mkdir()
    image = QImage(120, 80, QImage.Format_RGB32)
    image.fill(Qt.blue)
    assert image.save(str(folder / "cover.png"))
    selected = str(tmp_path / "manual.png")
    image.fill(Qt.red)
    assert image.save(selected)
    window.infoPanel._covers["Props"] = str(tmp_path / "missing.png")
    items = [dict(sample(folder / f"{i}.wav"), library=lib) for i, lib in enumerate(("Doors", "Doors", "Props"))]
    items.append(dict(sample(tmp_path / "3.wav"), library="Empty"))
    window.db.upsert_many(items)
    window._refresh()
    wait_results(window, 4)
    assert not window._cover_delegate._pending and not window._cover_delegate._cache

    def enable(dialog):
        (item,) = dialog.base_list.findItems("Library Cover", Qt.MatchExactly)
        assert item.checkState() == Qt.Unchecked
        item.setCheckState(Qt.Checked)
        return QDialog.Accepted

    monkeypatch.setattr(app_module.ColumnVisibilityDialog, "exec", enable)
    window._open_col_vis()
    assert not table.isColumnHidden(COL_COVER)

    def center_color(row):
        rect = table.visualRect(table.model().index(row, COL_COVER))
        cell = table.viewport().grab(rect).toImage()
        return cell.pixelColor(cell.rect().center())

    until(lambda: all(center_color(i) == QColor(Qt.blue) for i in range(3)))
    assert center_color(3) != QColor(Qt.blue)
    panel = window.infoPanel
    info = SimpleNamespace(duration=0.2, samplerate=48000, channels=2, subtype="PCM_24")
    panel.show_file(SimpleNamespace(path=items[0]["path"], size=512, row=items[0], info=info), None)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (selected, ""))
    panel.pick_cover.click()
    assert window._settings["library_covers"]["Doors"] == selected
    assert [center_color(i) for i in range(3)] == [QColor(Qt.red), QColor(Qt.red), QColor(Qt.blue)]
    table.setColumnWidth(COL_COVER, 126)
    layout = window._gather_layout()
    table.setColumnHidden(COL_COVER, True)
    assert window._apply_layout(layout)
    assert table.columnWidth(COL_COVER) == 126


def test_personal_table_info_filters_and_suggestions(window, tmp_path):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QPushButton

    from soundexplorer_ui.personal import TagEdit, star_boxes
    from soundexplorer_ui.results import COL_COLOR, COL_PERSONAL, COL_RATING

    w = window
    w.resize(1500, 850)
    wait_results(w, 0)
    paths = [tmp_path / f"test{i}.wav" for i in range(2)]
    for path in paths:
        w.db.upsert(sample(path))
    w._refresh()
    wait_results(w, 2)
    table = w.tbl
    table.selectAll()

    def cell(column):
        index = table.model().index(0, column)
        table.scrollTo(index)
        QApplication.processEvents()
        return table.visualRect(index)

    star = list(star_boxes(cell(COL_RATING)))[3][1].center()
    QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=star)
    wait_results(w, 2)
    assert [table.model().note(p)[0] for p in paths] == [4, 4]
    assert len(table.get_selected_paths()) == 2

    def choose_color():
        menu = QApplication.activePopupWidget()
        if menu:
            QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(menu.actions()[0]).center())

    QTimer.singleShot(30, choose_color)
    QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=cell(COL_COLOR).center())
    wait_results(w, 2)
    assert [table.model().note(p)[1] for p in paths] == ["Red", "Red"]
    table.clearSelection()
    QTest.mouseDClick(table.viewport(), Qt.LeftButton, pos=cell(COL_PERSONAL).center())
    editor = table.findChild(TagEdit)
    editor.setText("metal, heavy hit")
    QTest.keyClick(editor, Qt.Key_Return)
    wait_results(w, 2)
    assert table.model().note(paths[0])[:3] == (4, "Red", "metal, heavy hit")
    w.infoPanel.path = str(paths[0])
    w.personalInfo.refresh()
    assert w.personalInfo.stars.rating == 4 and w.personalInfo.tags.text() == "metal, heavy hit"
    QTest.mouseClick(w.personalInfo.stars.stars[3], Qt.LeftButton)
    wait_results(w, 2)
    assert table.model().note(paths[0])[0] == 0
    QTest.mouseClick(w.personalInfo.stars.stars[4], Qt.LeftButton)
    wait_results(w, 2)
    w.inp.setText("test")
    w._refresh()
    wait_results(w, 2)
    filters = w.personalFilters
    QTest.mouseClick(filters.button, Qt.LeftButton)
    popup = filters.popup
    QTest.mouseClick(popup.stars.stars[3], Qt.LeftButton)
    QTest.mouseClick(next(b for b in popup.findChildren(QPushButton) if b.accessibleName() == "Red"), Qt.LeftButton)
    QTest.mouseClick(popup.tags.viewport(), Qt.LeftButton, pos=popup.tags.visualItemRect(popup.tags.item(0)).center())
    assert popup.tags.item(0).checkState() == Qt.Checked
    popup.close()
    wait_results(w, 1)
    assert table.model().rows[0]["path"] == str(paths[0]) and filters.isVisible()
    QTest.mouseClick(filters.chips.itemAt(2).widget(), Qt.LeftButton)
    wait_results(w, 2)
    assert "metal" not in w.inp.text() and "@Red" in w.inp.text()
    QTest.mouseClick(filters.clear, Qt.LeftButton)
    assert w.inp.text() == "test" and filters.isHidden()
    w.activateWindow()
    w.inp.setFocus()
    until(w.inp.hasFocus)
    w.inp.setText("test #he")
    w.inp._show_suggestions()
    assert w.inp._popup.item(0).text() == 'test #"heavy hit"'
    w.inp.dismiss()


def test_clip_sidebar_and_transport_roundtrip(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    from soundexplorer_ui.spotting import current_bin

    w = window
    w.resize(1500, 850)
    wait_results(w, 0)
    path = tmp_path / "rain.wav"
    sf.write(path, np.zeros(48000), 48000)
    w.db.upsert(sample(path, 1))
    w._settings["auto_play"] = False
    w._refresh()
    wait_results(w, 1)
    monkeypatch.setattr(w.player, "_ensure_stream", lambda: True)
    w.player._output_sr, w.player._output_ch = 48000, 2
    w.tbl.setCurrentCell(0, COL_FILENAME)
    w._request_preview(False, 0)
    until(lambda: w._loaded_fp == str(path))
    w.ucsBrowser.tabs.setCurrentIndex(2)
    c = w.clips
    assert c.isVisible() and c.groups.currentText() == "Unsorted" and not current_bin(w)
    for start in (1000, 22000):
        w.wav.select_frames(start, start + 4000)
        QTest.mouseClick(w.bAddClip, Qt.LeftButton)
    assert [(t["label"], t["start"]) for t in c.rows] == [("rain 01", 1000), ("rain 02", 22000)]
    assert w.wav.timeline.selection == (22000, 26000)
    QTest.mouseClick(w.bUndoClip, Qt.LeftButton)
    assert len(c.rows) == 1
    w.bAddClip.click()
    c.list.setCurrentRow(1)
    c.reorder(0)
    assert [t["start"] for t in c.rows] == [22000, 1000]
    c.replace(dict(c.rows[0], favorite=True))
    c.groups.setCurrentIndex(2)
    assert len(c.rows) == 1 and c.rows[0]["start"] == 22000
    c.groups.setCurrentIndex(0)
    assert len(c.rows) == 2 and not c.can_reorder()
    first_clip = c.rows[0]
    c.select_group(w.studio.create("Scene 7"))
    c.move_to([first_clip], "Scene 7")
    assert [t["id"] for t in c.rows] == [first_clip["id"]]
    assert c.rows[0]["favorite"] and c.rows[0]["start"] == 22000
    c.move_to(c.rows, "")
    assert len(c.rows) == 2
    c.select_group("Scene 7")
    w.bAddClip.click()
    assert len(c.rows) == 1 and c.rows[0]["bin"] == "Scene 7"
    c.list.setCurrentRow(0)
    drag = MagicMock()
    drag.exec.return_value = Qt.CopyAction
    monkeypatch.setattr("soundexplorer_ui.spotting.QDrag", lambda table: drag)
    c.list.startDrag(Qt.CopyAction)
    urls = drag.setMimeData.call_args.args[0].urls()
    assert len(urls) == 1 and sf.info(urls[0].toLocalFile()).frames == 4000
    assert c.rows[0]["status"] == "Transferred"
    w.pitchLabel.selectAll()
    QTest.keyClicks(w.pitchLabel, "-12")
    QTest.keyClick(w.pitchLabel, Qt.Key_Return)
    assert w.player.speed == 0.5 and w.spdLabel.text() == "50%"
    QTest.mouseClick(w.bReverse, Qt.LeftButton)
    QTest.mouseClick(w.bMatch, Qt.LeftButton)
    assert w.player.options.reverse and w.player.options.match
    w.pitchLabel.setText("12")
    w.pitchLabel.commit()
    assert w.spdLabel.text() == "200%" and w.pitchLabel.text() == "12 st"
    QTest.mouseDClick(w.spdLabel, Qt.LeftButton)
    assert w.player.speed == 1 and w.pitchLabel.text() == "0 st"
    w.spdSld.setValue(50)
    w.eq.monitor.setCurrentText("Mono")
    w.volSld.setValue(42)
    w.reference_buttons["A"].click()
    QTest.mouseClick(w.bResetTransport, Qt.LeftButton)
    assert w.player.speed == 1 and w.spdLabel.text() == "100%" and w.pitchLabel.text() == "0 st"
    assert not w.bReverse.isChecked() and not w.player.options.reverse
    assert w.bMatch.isChecked() and w.player.options.match and w.player.options.route == "Mono"
    assert w.reference_buttons["A"].reference and w.player.vol == 0.42


def test_clip_inline_name_search_and_update_same_source(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf
    from PySide6.QtWidgets import QLineEdit

    from soundexplorer_core.studio import recording

    w = window
    w.resize(1470, 820)
    wait_results(w, 0)
    path = tmp_path / "rain.wav"
    sf.write(path, np.zeros(48000), 48000)
    w.db.upsert(sample(path, 1))
    w._settings["auto_play"] = False
    monkeypatch.setattr(w.player, "_ensure_stream", lambda: True)
    w.player._output_sr, w.player._output_ch = 48000, 2
    original = recording(path, w.db.path)
    w.studio.save([
        dict(original, label="rain 01", start=100, anchor=600, end=8000, note="keep", favorite=True),
        dict(original, label="rain 02", start=9000, anchor=9000, end=12000),
    ])
    w._refresh()
    wait_results(w, 1)
    w.ucsBrowser.tabs.setCurrentIndex(2)
    clips = w.clips.list
    clips.setCurrentRow(0)
    clips.setFocus()
    for key in (Qt.Key_Escape, Qt.Key_Return):
        QTest.keyClick(clips, Qt.Key_F2)
        editor = next(e for e in clips.findChildren(QLineEdit) if e.isVisible())
        assert editor.text() == "rain 01"
        editor.setText("雨滴 Solo")
        QTest.keyClick(editor, key)
        QApplication.processEvents()
    first, other = w.studio.picks()
    assert first["label"] == "雨滴 Solo"
    w.inp.setText("雨滴 solo")
    until(lambda: w.clipMatches.count() == 1 and not w.tbl.rowCount())
    assert w.searchNotice.isHidden() and w.clipMatches.y() < w.tbl.y()
    assert w.bUpdateClip.isHidden()
    w.clipMatches.setCurrentRow(0)
    QTest.keyClick(w.clipMatches, Qt.Key_Return)
    until(lambda: w.bUpdateClip.isVisible())
    w._stop()
    assert w.wav.timeline.selection == (100, 8000)
    w.wav.select_frames(250, 6500)
    w.spdSld.setValue(75)
    w.bReverse.click()
    w.bUpdateClip.click()
    updated, untouched = w.studio.picks()
    assert untouched == other
    assert updated == dict(first, start=250, end=6500, speed=0.75, reverse=True)
    w.bUpdateClip.click()
    assert list(w.studio.picks()) == [updated, other]
    w.inp.setText("rain")
    until(lambda: w.clipMatches.count() == 1 and w.tbl.rowCount() == 1)
    assert w.clipMatches.item(0).data(Qt.UserRole)["id"] == other["id"]
    w.tbl.setCurrentCell(0, COL_FILENAME)
    w._request_preview(False, 0)
    until(lambda: not w._preview.pending)
    assert w.bUpdateClip.isHidden() and w.bAddClip.isVisible()
    w.inp.clear()
    until(lambda: w.clipMatches.isHidden())


def test_clip_sidebar_delete_filtered_selection(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMessageBox

    from soundexplorer_core.studio import recording
    from soundexplorer_ui.spotting import show_picks

    w = window
    w.resize(1500, 850)
    wait_results(w, 0)
    path = tmp_path / "rain.wav"
    sf.write(path, np.zeros(48000), 48000)
    original = path.read_bytes()
    clip = dict(recording(path), label="Rain", favorite=True, end=12000)
    w.studio.save([clip, dict(clip, label="Keep", start=12000, anchor=12000, end=24000, favorite=False)])
    group = w.studio.create("Scene")
    w.studio.save([clip], group)
    w.ucsBrowser.tabs.setCurrentIndex(2)
    panel = w.clips
    panel.groups.setCurrentIndex(2)
    panel.query.setText("rain")
    show_picks(w)
    assert len(panel.rows) == 2 and len(w.picks.rows) == 2
    sidebar_hint = panel.list.item(0).toolTip()
    manager_hint = w.picks.table.item(0, 0).toolTip()
    assert "Drag waveform" in sidebar_hint and str(path) not in sidebar_hint
    assert "Sync" in manager_hint and str(path) not in manager_hint
    panel.list.selectAll()
    question = MagicMock(return_value=QMessageBox.No)
    monkeypatch.setattr(QMessageBox, "question", question)
    QTest.keyClick(panel.list, Qt.Key_Delete)
    question.assert_called_once()
    assert len(list(w.studio.picks(None))) == 3
    question.return_value = QMessageBox.Yes
    QTest.mouseClick(panel.delete_button, Qt.LeftButton)
    assert not panel.rows and not panel.delete_button.isEnabled()
    assert panel.query.text() == "rain" and w.ucsBrowser.tabs.tabText(2) == "Clips (1)"
    assert [row["label"] for row in w.picks.rows] == ["Keep"]
    panel.groups.setCurrentIndex(0)
    panel.list.setCurrentRow(0)
    QTest.keyClick(panel.list, Qt.Key_Delete)
    assert not list(w.studio.picks(None)) and not w.picks.rows

    def choose_delete():
        menu = QApplication.activePopupWidget()
        for action in menu.actions():
            if action.text().startswith("Delete clip"):
                QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(action).center())
                return
        menu.close()

    panel.added("", w.studio.save([clip]))
    panel.list.setCurrentRow(0)
    QTimer.singleShot(30, choose_delete)
    panel.context(panel.list.visualItemRect(panel.list.item(0)).center())
    assert not panel.rows and not panel.last_add and w.bUndoClip.isHidden()
    assert path.read_bytes() == original
    w.picks.close()


def test_clip_pitch_and_reverse_end_before_next_preview(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    w = window
    w.resize(1500, 850)
    wait_results(w, 0)
    for name in ("a.wav", "b.wav"):
        path = tmp_path / name
        sf.write(path, np.zeros(48000), 48000)
        w.db.upsert(sample(path, 1))
    monkeypatch.setattr(w.player, "_ensure_stream", lambda: True)
    w.player._output_sr, w.player._output_ch = 48000, 2
    w._settings["auto_play"] = False
    w._refresh()
    wait_results(w, 2)
    w.tbl.setCurrentCell(0, COL_FILENAME)
    until(lambda: w.player.ok)
    w.ucsBrowser.tabs.setCurrentIndex(2)
    w.pitchLabel.setText("-24")
    w.pitchLabel.commit()
    w.bReverse.click()
    w.wav.select_frames(2000, 14000)
    w.bAddClip.click()
    w.bResetTransport.click()
    w.bMatch.click()
    w.clips.list.setCurrentRow(0)
    QTest.keyClick(w.clips.list, Qt.Key_Return)
    until(lambda: w.player.playing)
    assert w.player.speed == 0.25 and w.player.options.reverse
    assert w.pitchLabel.text() == "-24 st" and w.bReverse.isChecked()
    w._stop()
    w._request_preview(False, 0, restoring=True)
    until(lambda: not w._preview.pending)
    assert w.wav.timeline.selection == (2000, 14000)
    assert w.player.speed == 0.25 and w.player.options.reverse

    starts = []
    w.player.playbackStateChanged.connect(
        lambda playing: starts.append((w.player.speed, w.player.options.reverse)) if playing else None
    )
    w._settings["auto_play"] = True
    w.tbl.setCurrentCell(1, COL_FILENAME)
    until(lambda: w.player.playing and w._loaded_fp == str(tmp_path / "b.wav"))
    assert starts == [(1.0, False)]
    assert w.spdSld.value() == 100 and w.spdLabel.text() == "100%" and w.pitchLabel.text() == "0 st"
    assert not w.bReverse.isChecked() and not w.player.options.reverse
    assert w.player.options.match
    w.clips.play()
    until(lambda: not w._preview.pending)
    assert w.player.speed == 0.25 and w.player.options.reverse
    w._audition.audition_at(str(tmp_path / "a.wav"), 0.5)
    until(lambda: not w._preview.pending)
    assert w.player.playing and starts[-1] == (1.0, False)
    assert w.wav.timeline.selection is None


def test_wave_file_summary_and_multichannel_layers(window):
    import numpy as np

    w = window
    w.resize(930, 570)
    w._settings.update(font_size=18, font_family="Arial")
    w._apply_theme()
    name = "Very_Long_Door_Impact_Take_02.wav"
    w.lInfo.resize(220, 30)
    w.lInfo.set_file(name, 96000, "Stereo")
    w.wav.load(np.ones((120, 6), dtype=np.float32), 48000, 0.0025)
    QApplication.processEvents()
    assert w.wav.channel_count == 6
    assert w.lInfo.text().endswith("Take_02.wav")
    assert w.lInfo.toolTip().startswith(name) and "96 kHz" in w.lInfo.toolTip()
    w.wav.select_frames(11, 29)
    assert not w.wav.grab().isNull()
    assert w.wav.plot_height == w.wav.height() - w.wav.ruler_height
    w.wav.fit_selection()
    until(lambda: w.wav.detail is not None)
    assert w.wav.detail.shape[0] == 6
    assert w.wav.detail.min() == 1


def test_inspector_states_and_disclosure(window, tmp_path):
    from types import SimpleNamespace

    from PySide6.QtWidgets import QLabel, QPlainTextEdit, QPushButton

    window.resize(1280, 720)
    wait_results(window, 0)
    panel = window.infoPanel
    path = str(tmp_path / "door.wav")
    row = dict(analysis_state="pending", loudness_rms=-17, descr="<b>text</b>", metadata_json='{"source":"take 1"}')
    preview = SimpleNamespace(
        path=path,
        size=2000,
        row=row,
        info=SimpleNamespace(duration=0.2, samplerate=48000, channels=2, subtype="PCM_24"),
    )

    def texts():
        QApplication.processEvents()
        return [label.text() for label in panel.scroll.widget().findChildren(QLabel) if label.isVisible()]

    panel.show_file(preview, None)
    assert "Awaiting analysis" in texts() and "-17.0 dBFS" not in texts()
    readers = {r.accessibleName(): r for r in panel.findChildren(QPlainTextEdit)}
    assert readers["Full path"].toPlainText() == path
    assert readers["Description"].toPlainText() == "<b>text</b>"
    assert not readers["Raw metadata"].isVisible()
    next(b for b in panel.findChildren(QPushButton) if b.text() == "Raw Metadata").click()
    assert readers["Raw metadata"].isVisible()
    row.update(analysis_state="ready", loudness_peak=-3.25)
    panel.show_file(preview, None)
    assert {"Mono RMS", "Mono peak", "-17.0 dBFS", "-3.2 dBFS"}.issubset(texts()) and not panel.collapsed
    preview.info.channels = 1
    panel.show_file(preview, None)
    assert {"RMS", "Peak", "-17.0 dBFS"}.issubset(texts()) and "Mono peak" not in texts()
    row.update(analysis_state="failed", analysis_error="Bad source")
    panel.show_file(preview, b"bad art")
    assert "Analysis failed" in texts() and "-17.0 dBFS" not in texts()
    assert panel.cover.isHidden()
    window._reset_details(3)
    assert texts() == ["3 files selected"]
    window._preview_failed(window._preview.generation, "error")
    assert texts() == ["Cannot preview this file"]


def test_inspector_reuses_sections_and_copies_only_the_current_path(window, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from PySide6.QtWidgets import QPushButton

    from soundexplorer_ui import panels

    wait_results(window, 0)
    panel = window.infoPanel
    preview = SimpleNamespace(
        path=str(tmp_path / "one.wav"),
        size=1024,
        info=SimpleNamespace(duration=0.2, samplerate=48000, channels=2, subtype="PCM_24"),
        row={"descr": "First"},
    )
    panel.show_file(preview, None)
    copy = next(b for b in panel.findChildren(QPushButton) if b.toolTip() == "Copy full path")
    clipboard = MagicMock()
    monkeypatch.setattr(panels, "QApplication", SimpleNamespace(clipboard=lambda: clipboard))
    path = panel._readers["Full path"]
    description = panel._readers["Description"]
    grid = panel._sections["File"][-1]
    count = grid.rowCount()
    for i in range(5):
        panel._empty("Loading details…")
        copy.click()
        clipboard.setText.assert_not_called()
        preview.path = str(tmp_path / f"take_{i}.wav")
        preview.row = {} if i % 2 else {"descr": f"Description {i}"}
        panel.show_file(preview, None)
        QApplication.processEvents()
        assert path.toPlainText() == preview.path
        assert description.isHidden() == bool(i % 2)
        if not i % 2:
            assert description.toPlainText() == preview.row["descr"]
        assert grid.rowCount() == count
    copy.click()
    clipboard.setText.assert_called_once_with(preview.path)


@pytest.mark.parametrize("extension", ["wav", "flac", "mp3"])
def test_editor_clear_replace_and_preserve_samples(window, app_module, tmp_path, extension, monkeypatch):
    import numpy as np
    import soundfile as sf

    from soundexplorer_core.metadata import MetadataPatch, read_audio_metadata, write_metadata

    path = tmp_path / f"metal.{extension}"
    sf.write(path, np.sin(np.arange(12000) * 0.03) * 0.25, 48000)
    before = sf.read(path)[0]
    seed = dict(title="Hit", descr="Old", artist="A", category="Metal", library="Original")
    result = write_metadata(path, MetadataPatch.from_mapping(seed))
    assert result.success, result.error_message
    window.db.upsert(dict(sample(path), **seed))
    editor = app_module.MetadataEditorDialog([str(path)], window.db, window)
    assert not editor.save.isEnabled()
    editor.fields["artist"].setText("B")
    assert editor.modes["artist"].currentText() == "Replace"
    editor.fields["title"].clear()
    assert not editor.save.isEnabled()
    for key in ("title", "descr", "category"):
        editor.modes[key].setCurrentText("Clear")
    assert editor.save.isEnabled()

    def report_error(self):
        pytest.fail(self.detailedText() or self.text())

    monkeypatch.setattr(app_module.QMessageBox, "exec", report_error)
    editor._apply()
    assert editor.changed
    actual = read_audio_metadata(path)
    assert actual.title == actual.description == actual.category == ""
    assert actual.artist == "B" and actual.library == "Original"
    indexed = window.db.get_by_path(str(path))
    assert indexed["descr"] == indexed["title"] == indexed["category"] == ""
    assert json.loads(indexed["metadata_json"] or "{}") == actual.raw
    assert np.array_equal(sf.read(path)[0], before)


def test_metadata_fill_checks_disk_and_cancel_is_between_files(window, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    from soundexplorer_core.metadata import MetadataPatch, read_audio_metadata, write_metadata
    from soundexplorer_services import file_tasks

    paths = [tmp_path / f"track{i}.wav" for i in range(4)]
    for path in paths:
        sf.write(path, np.zeros(2400), 48000)
        window.db.upsert(sample(path))
    assert write_metadata(paths[0], MetadataPatch(artist="On disk")).success
    targets = [(str(x), window.db.path) for x in paths]
    task = file_tasks.MetadataTask(targets, {"artist": "New"}, fill={"artist"})

    def cancel(path, patch, *, expected_stat):
        result = write_metadata(path, patch, expected_stat=expected_stat)
        task.requestInterruption()
        return result

    monkeypatch.setattr(file_tasks, "write_metadata", cancel)
    task.start()
    assert task.wait(5000)
    assert (task.processed, task.skipped, task.written, task.failures) == (2, 1, 1, [])
    assert [read_audio_metadata(p).artist for p in paths] == ["On disk", "New", "", ""]
    missing = [(str(tmp_path / f"missing{i}.wav"), window.db.path) for i in range(12)]
    failed = file_tasks.MetadataTask(missing, {"title": "X"})
    failed.start()
    assert failed.wait(5000)
    assert len(failed.failures) == 12 and missing[-1][0] in failed.failures[-1]


def test_audio_settings_live_stream_buffer_and_missing_device(window, app_module, monkeypatch):
    from PySide6.QtWidgets import QLabel

    from soundexplorer_ui.settings import _resolve_audio_device

    devices = [
        dict(name="USB", hostapi=0, max_output_channels=2, default_samplerate=48000),
        dict(name="Studio", hostapi=1, max_output_channels=8, default_samplerate=96000),
    ]
    apis = [
        dict(name="Windows WASAPI", devices=[0], default_output_device=0),
        dict(name="ASIO", devices=[1], default_output_device=1),
    ]
    monkeypatch.setattr(app_module.sd, "query_devices", lambda *a, **kw: devices[0] if a or kw else devices)
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: apis)
    settings = dict(window._settings, audio_device_descriptor=dict(name="Missing", host_api="asio"), audio_device=1)
    assert _resolve_audio_device(settings)[0] == 0
    assert window.player.output_status() is None
    stream = MagicMock(device=0, samplerate=48000, channels=2, latency=0.008)
    monkeypatch.setattr(app_module.sd, "OutputStream", lambda **kw: stream)
    window.player.configure_output(0, 256)
    assert window.player._ensure_stream()
    d = app_module.SettingsDialog(settings, window)
    panel = d.audioPanel
    assert panel.cbSys.currentData() == -1 and "audio_device" not in panel.gather()
    assert "8.00 ms" in [label.text() for label in panel.findChildren(QLabel)]
    panel.cbSys.setCurrentIndex(panel.cbSys.findText("ASIO"))
    panel.cbBuf.setCurrentIndex(panel.cbBuf.findData(128))
    assert "1.33 ms at 96000 Hz" in panel.lblLat.text()
    assert panel.gather()["audio_device_descriptor"] == dict(name="Studio", host_api="asio", index=1)
    assert window.player.output_status()["requested"] == 256
    d.reject()
    assert d.settings == settings


def test_apply_can_return_to_original_audio_device(window, app_module, monkeypatch):
    devices = [dict(name=name, max_output_channels=2, default_samplerate=48000) for name in ("A", "B")]
    monkeypatch.setattr(app_module.sd, "query_devices", lambda *a, **kw: devices[0] if a or kw else devices)
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [dict(name="ASIO", devices=[0, 1])])
    dialog = app_module.SettingsDialog(dict(window._settings, audio_device=0), window)
    panel = dialog.audioPanel
    assert panel.cbOutput.currentData() == 0
    panel.cbOutput.setCurrentIndex(1)
    dialog.apply_button.click()
    assert dialog.settings["audio_device"] == 1
    panel.cbOutput.setCurrentIndex(0)
    dialog.accept()
    assert dialog.settings["audio_device"] == 0 and dialog.settings["audio_device_descriptor"]["name"] == "A"


def test_settings_validation_path_switch_restart_and_restore(app_module, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    paths = app_module.RUNTIME_PATHS
    db, cache, transfer = [tmp_path / d for d in ("database", "store", "export")]
    for folder in (db, cache, transfer):
        folder.mkdir()
    win = app_module.MainWindow()
    try:
        d = app_module.SettingsDialog(win._settings, win, paths=paths, persist=lambda data: False)
        d.leDB.setText(str(tmp_path / "missing"))
        d.accept()
        assert not d.result() and "writable" in d.message.text()
        d.leDB.setText(str(db))
        d.accept()
        assert not d.result() and "Could not save" in d.message.text() and d.settings == win._settings
        d.reject()

        def change(self):
            self.leDB.setText(str(db))
            self.leCache.setText(str(cache))
            self.leTR.setText(str(transfer))
            self.chkAuto.setChecked(False)
            self.accept()
            assert self.restart
            return self.result()

        monkeypatch.setattr(app_module.SettingsDialog, "exec", change)
        win._open_settings()
        assert Path(win.wav._transfer_dir) == transfer and not win._settings["auto_play"]
        assert Path(win.db.path).parent == paths.data
        assert win._wave_store.analysis.directory.parent == paths.cache
    finally:
        win.close()
    second = app_module.MainWindow()
    try:
        assert Path(second.db.path).parent == db and not second._settings["auto_play"]
        assert second._wave_store.analysis.directory.parent == cache / "SoundExplorerCache"
        assert Path(second.wav._transfer_dir) == transfer

        def restore(self):
            for field, _ in self.locations.values():
                field.clear()
            self.accept()
            return self.result()

        monkeypatch.setattr(app_module.SettingsDialog, "exec", restore)
        second._open_settings()
        assert Path(second.wav._transfer_dir) == paths.transfer
    finally:
        second.close()
    third = app_module.MainWindow()
    try:
        assert Path(third.db.path).parent == paths.data
        assert third._wave_store.analysis.directory.parent == paths.cache
        assert (db / "meta.db").is_file()
    finally:
        third.close()


def test_settings_shortcuts_conflict_lookup_and_narrow_pages(window, app_module, monkeypatch):
    from PySide6.QtGui import QKeySequence, QShortcut
    from PySide6.QtWidgets import QLabel

    from soundexplorer_ui.shortcuts import shortcut_rows

    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    rows = shortcut_rows(window)
    assert not any(conflict for _, _, conflict in rows)
    assert {"Space", "Ctrl+M", "F9", "Shift+F", "Left", "Right"} <= {key for key, _, _ in rows}
    duplicate = QShortcut(QKeySequence("Ctrl+M"), window)
    duplicate.setWhatsThis("Duplicate")
    window._settings.update(theme="contrast", font_size=18)
    window._apply_theme()
    dialog = app_module.SettingsDialog(window._settings, window)
    # The offscreen Qt font uses 18 px square glyphs even for narrow Latin letters.
    # Keep the same text capacity as the 710 px Windows viewport.
    dialog.resize(max(710, 70 * dialog.fontMetrics().averageCharWidth()), 475)
    dialog.show()
    assert [dialog.nav.item(i).text() for i in range(9, dialog.pages.count())] == [
        "Help",
        "Updates",
        "Feedback",
        "About",
    ]
    assert dialog.nav.item(7).text() == "Integrations"
    for i in range(dialog.pages.count()):
        dialog.nav.setCurrentRow(i)
        QApplication.processEvents()
        page = dialog.pages.currentWidget()
        assert page.horizontalScrollBar().maximum() == 0
        assert dialog.buttons.isVisible()
    dialog.nav.setCurrentRow(8)
    assert any("Conflicting" in label.text() and "Ctrl+M" in label.text() for label in dialog.findChildren(QLabel))
    dialog.shortcutSearch.setText("Ctrl+M")
    matches = [label.text() for _, item, label, _ in dialog.shortcuts.rows if item.isVisible()]
    assert matches == ["Edit metadata", "Duplicate"]
    dialog.chkRegion.setChecked(False)
    assert not dialog.sbThreshold.isEnabled()
    dialog.reject()


def test_settings_shortcut_editor_conflicts_find_and_save(window, app_module, monkeypatch):
    from PySide6.QtWidgets import QLabel, QPushButton

    from soundexplorer_ui.shortcut_page import ShortcutEditor
    from soundexplorer_ui.shortcuts import active_key

    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])

    def change(dialog):
        dialog.show()
        assert dialog.nav.currentItem().text() == "Help"
        view = next(b for b in dialog.findChildren(QPushButton) if b.text() == "View shortcuts")
        QTest.keyClick(view, Qt.Key_Return)
        QApplication.processEvents()
        page = dialog.shortcuts
        assert dialog.pages.currentWidget() is page

        def editor():
            QApplication.processEvents()
            return next(e for e in dialog.findChildren(ShortcutEditor) if e.isVisible())

        find = next(b for b in page.findChildren(QPushButton) if b.text() == "Find by key")
        find.click()
        QTest.keyClick(editor().pad, Qt.Key_B, Qt.ControlModifier)
        assert [r.command for r, item, _, _ in page.rows if item.isVisible()] == ["add_clip"]
        QTest.keyClick(page.search, Qt.Key_Escape)
        assert not page.search.text() and dialog.isVisible()
        page.search.setText("missing command")
        assert page.empty.isVisible()
        page.search.clear()
        button = next(b for row, _, _, b in page.rows if row.command == "add_clip")
        button.click()
        edit = editor()
        QTest.keyClick(edit.pad, Qt.Key_M, Qt.ControlModifier)
        assert "Edit metadata" in edit.warning.text() and not edit.confirm.isEnabled()
        QTest.keyClick(edit.pad, Qt.Key_Space)
        assert not edit.confirm.isEnabled()
        QTest.keyClick(edit.pad, Qt.Key_J, Qt.ControlModifier)
        QTest.keyClick(edit.pad, Qt.Key_Return)
        assert dialog.body.isEnabled() and button.text() == "Ctrl+J"
        assert active_key(window.commandShortcuts["add_clip"]) == "Ctrl+B"
        assert any("Ctrl+J" in label.text() for label in dialog.findChildren(QLabel, "guideBody"))
        page.sections["Clips"][1].click()
        assert not page.overrides()
        button.click()
        edit = editor()
        QTest.keyClick(edit.pad, Qt.Key_J, Qt.ControlModifier)
        QTest.mouseClick(edit.confirm, Qt.LeftButton)
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(app_module.SettingsDialog, "exec", change)
    window._open_settings(page="Help")
    assert app_module.load_config()["shortcut_keys"] == {"add_clip": "Ctrl+J"}
    assert "Ctrl+J" in window.bAddClip.toolTip()
    assert active_key(window.commandShortcuts["add_clip"]) == "Ctrl+J"
    dialog = app_module.SettingsDialog(window._settings, window)
    dialog.shortcuts.restore(dialog.shortcuts.groups["Clips"])
    dialog.reject()
    assert active_key(window.commandShortcuts["add_clip"]) == "Ctrl+J"
    assert app_module.load_config()["shortcut_keys"] == {"add_clip": "Ctrl+J"}


def test_settings_shortcut_mouse_scope_and_restore(window, app_module):
    from soundexplorer_ui.shortcuts import active_key, apply_shortcuts

    window._settings["shortcut_keys"] = {"reverse": "Ctrl+Mouse 4", "new_tab": ""}
    apply_shortcuts(window)
    assert active_key(window.commandShortcuts["new_tab"]) == ""
    assert active_key(window.commandShortcuts["reverse"]) == "Ctrl+Mouse 4"
    toggle = MagicMock()
    window.commandShortcuts["reverse"].activated.connect(toggle)
    QTest.mouseClick(window.tbl.viewport(), Qt.BackButton, Qt.ControlModifier)
    toggle.assert_called_once()
    QTest.mouseClick(window.tbl.viewport(), Qt.BackButton)
    toggle.assert_called_once()
    dialog = app_module.SettingsDialog(window._settings, window)
    QTest.mouseClick(dialog.nav.viewport(), Qt.BackButton, Qt.ControlModifier)
    QTest.keyClick(dialog, Qt.Key_Escape)
    window._settings["shortcut_keys"] = {"reverse": "Ctrl+M", "add_clip": []}
    apply_shortcuts(window)
    assert active_key(window.commandShortcuts["reverse"]) == "Ctrl+Shift+R"
    assert active_key(window.commandShortcuts["add_clip"]) == "Ctrl+B"
    QTest.mouseClick(window.tbl.viewport(), Qt.BackButton, Qt.ControlModifier)
    # Offscreen Qt retains the modifiers of its last synthetic mouse event.
    QTest.mouseClick(window.tbl.viewport(), Qt.BackButton)
    toggle.assert_called_once()


def test_settings_feedback_and_about_destinations(window, app_module, monkeypatch):
    from PySide6.QtWidgets import QLabel, QPlainTextEdit, QPushButton

    from soundexplorer_core import __version__
    from soundexplorer_ui import settings

    opened = MagicMock(return_value=False)
    monkeypatch.setattr(settings.QDesktopServices, "openUrl", opened)
    clipboard = MagicMock()
    monkeypatch.setattr(settings.QApplication, "clipboard", lambda: clipboard)
    dialog = app_module.SettingsDialog(window._settings, window)
    dialog.nav.setCurrentRow(11)
    dialog.show()
    buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
    copy = buttons["Copy feedback report"]
    draft = dialog.findChild(QPlainTextEdit, "reportDraft")
    draft.setPlainText("   ")
    assert not copy.isEnabled()
    draft.setPlainText("  Test report  ")
    copy.click()
    clipboard.setText.assert_called_once_with(f"SoundExplorer {__version__}\nTest report")
    opened.assert_not_called()
    buttons["Open GitHub Issues"].click()
    assert opened.call_args.args[0].toString() == "https://github.com/Meidios/SoundExplorer/issues"
    assert any("browser" in label.text() and label.isVisible() for label in dialog.findChildren(QLabel, "warning"))
    opened.return_value = True
    buttons["Open log folder"].click()
    assert Path(opened.call_args.args[0].toLocalFile()) == app_module.RUNTIME_PATHS.logs
    dialog.nav.setCurrentRow(12)
    buttons["meidios.cc"].click()
    assert opened.call_args.args[0].toString() == "https://www.meidios.cc/products/?app=soundexplorer"
    buttons["github.com"].click()
    assert opened.call_args.args[0].toString() == "https://github.com/Meidios/SoundExplorer/releases/"
    dialog.nav.setCurrentRow(11)
    assert draft.toPlainText().strip() == "Test report"
    dialog.reject()


def test_filter_restore_keeps_loaded_audio_and_selection(window, app_module, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    monkeypatch.setattr(app_module.sd, "OutputStream", MagicMock())
    monkeypatch.setattr(
        app_module.sd, "query_devices", lambda *a, **kw: dict(max_output_channels=2, default_samplerate=48000)
    )
    monkeypatch.setattr(window, "_start_fast_waveform", lambda fp: None)
    monkeypatch.setattr(window, "_start_wf_analysis", lambda fp: None)
    path = tmp_path / "chain.wav"
    sf.write(path, np.zeros(4800), 48000)
    window.db.upsert(sample(path))
    window._refresh()
    wait_results(window, 1)
    window._settings["auto_play"] = False
    window.tbl.setCurrentCell(0, 1)
    until(lambda: window.infoPanel.path == str(path))
    window.wav.select_frames(20, 200)
    load = MagicMock(wraps=window.player.load)
    monkeypatch.setattr(window.player, "load", load)
    window.inp.setText("chain")
    window._on_search_committed("chain")
    wait_results(window, 1)
    until(lambda: window.infoPanel.path == str(path))
    load.assert_not_called()
    assert window.wav.timeline.selection == (20, 200)
    window.inp.setText("absent")
    window._on_search_committed("absent")
    wait_results(window, 0)
    assert window.infoPanel.path is None and window._prepared is None


def test_language_preference_is_committed_only_on_save(window, app_module, monkeypatch):
    from soundexplorer_ui import settings
    from soundexplorer_ui.i18n import is_chinese

    monkeypatch.setattr(settings, "_build_audio_systems", lambda: [])
    assert window._settings["language"] == "en"
    dialog = settings.SettingsDialog(window._settings, window, persist=lambda _: False)
    dialog.cbLanguage.setCurrentIndex(dialog.cbLanguage.findData("zh_CN"))
    assert dialog.restart and "重启" in dialog.message.text()
    dialog.accept()
    assert not dialog.result() and dialog.settings["language"] == "en"
    dialog.reject()
    assert app_module.load_config()["language"] == "en"

    def select_chinese(self):
        self.cbLanguage.setCurrentIndex(self.cbLanguage.findData("zh_CN"))
        self.accept()
        return self.result()

    monkeypatch.setattr(settings.SettingsDialog, "exec", select_chinese)
    window._open_settings()
    assert app_module.load_config()["language"] == "zh_CN"
    assert not is_chinese() and window.COLS[1] == "Filename"


def test_chinese_workspace_and_bilingual_ucs(app_module, tmp_path, monkeypatch):
    from soundexplorer_ui import settings
    from soundexplorer_ui.delivery import ExportDialog
    from soundexplorer_ui.dialogs import MetadataEditorDialog
    from soundexplorer_ui.i18n import set_language
    from soundexplorer_ui.ucs import UCSManager

    monkeypatch.setattr(settings, "_build_audio_systems", lambda: [])
    monkeypatch.setattr(UCSManager, "start_updates", lambda self: None)
    app_module.RUNTIME_PATHS.ensure_writable_directories()
    assert app_module.save_config(dict(app_module.load_config(), language="zh_CN"))
    win = None
    try:
        win = app_module.MainWindow()
        win._work._cancel_first_paint()
        win.resize(1440, 900)
        win.show()
        QApplication.processEvents()
        assert win.COLS[1] == "文件名" and win.bSpace.text() == "空间"
        assert win.eq.monitor.currentData() == "Auto" and win.eq.monitor.currentText() == "自动"
        dialog = settings.SettingsDialog(win._settings, win, persist=app_module.save_config)
        assert dialog.nav.item(0).text() == "常规" and dialog.cbLanguage.currentText() == "简体中文"
        assert dialog.apply_button.text() == "应用"
        assert not dialog.restart
        dialog.cbLanguage.setCurrentIndex(dialog.cbLanguage.findData("en"))
        dialog.apply_button.click()
        assert dialog.restart and "重启" in dialog.message.text() and not dialog.result()
        assert app_module.load_config()["language"] == "en"
        dialog.accept()
        assert dialog.restart and app_module.load_config()["language"] == "en"

        win.db.upsert(sample(tmp_path / "Save.wav"))
        browser = win.ucsBrowser
        browser.tabs.setCurrentIndex(1)
        browser.search.setText("武器 WEAPArmr")
        parent = browser.items["WEAPONS"]
        child = parent.child(0)
        assert parent.text(0) == "WEAPONS （武器）"
        assert child.text(0) == "ARMOR （护甲）    WEAPArmr"
        assert not child.isHidden() and parent.child(1).isHidden()
        assert browser._display_name("CUSTOM", "Save") == "Save"
        browser.choose(child, 0)
        assert (win._filters.category, win._filters.subcategory, win._filters.cateid) == ("WEAPONS", "ARMOR", "WEAPArmr")
        browser.toggle_popup()
        for mode in (browser.LIST, browser.ICONS, browser.TREE):
            browser.set_view(mode)
            assert browser.items["WEAPONS"].child(0).toolTip(0) == "WEAPONS （武器） / ARMOR （护甲）    WEAPArmr"
        browser.close_popup()

        editor = MetadataEditorDialog([str(tmp_path / "Save.wav")], win.db, win)
        editor.fields["title"].setText("Save")
        assert editor.modes["title"].currentText() == "替换"
        assert editor._validate() == {"title": "Replace"}
        editor.reject()
        export = ExportDialog(win, [{"channels": 2}])
        export.preset.setCurrentIndex(export.preset.findData("Game SFX"))
        assert export.controls["channels"].currentText() == "单声道"
        assert export.options().channels == "Mono"
        export.reject()
    finally:
        if win:
            win.close()
            QApplication.processEvents()
        set_language("en")


def test_ucs_browser_filters_by_id_or_pair_and_docks(window, tmp_path):
    window.resize(1440, 900)
    window.db.upsert_many([
        dict(sample(tmp_path / "helmet.wav"), cateid="weaparmr"),
        dict(sample(tmp_path / "plate.wav"), cat="WEAPONS", subcat="ARMOR"),
        dict(sample(tmp_path / "axe.wav"), cat="weapons", subcat="AXE"),
        dict(sample(tmp_path / "other.wav"), cat="other", subcat="ARMOR"),
    ])
    browser = window.ucsBrowser
    assert browser.tabs.currentIndex() == 0
    browser.tabs.setCurrentIndex(1)
    browser.search.setText("护甲")
    parent = browser.items["WEAPONS"]
    assert parent.text(0) == "WEAPONS" and parent.toolTip(0) == "WEAPONS"
    assert parent.child(0).text(0).split() == ["ARMOR", "WEAPArmr"]
    assert parent.child(0).toolTip(0).split() == ["WEAPONS", "/", "ARMOR", "WEAPArmr"]
    assert parent.isExpanded() and parent.child(1).isHidden()
    tree = browser.tree
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=tree.visualItemRect(parent).center())
    wait_results(window, 3)
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=tree.visualItemRect(parent.child(0)).center())
    wait_results(window, 2)
    assert window._filters.cateid == "WEAPArmr"
    browser.pop.click()
    assert browser.tabs.currentIndex() == 0 and browser.dialog.isVisible()
    browser.search.setText("武器 WEAPArmr")
    assert not parent.child(0).isHidden() and parent.child(1).isHidden()
    browser.search.setText("护甲")
    browser.dialog.close()
    assert browser.tabs.currentIndex() == 1 and browser.search.text() == "护甲"
    browser.search.clear()
    for mode in (browser.LIST, browser.ICONS):
        browser.views.button(mode).click()
        tree.scrollToItem(parent)
        QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=tree.visualItemRect(parent).center())
        assert tree.rootIndex() == tree.indexFromItem(parent)
        browser.back.click()
        assert not tree.rootIndex().isValid()


def test_ucs_picker_stages_single_file_and_keeps_browser_independent(window, app_module, tmp_path, monkeypatch):
    from soundexplorer_ui.dialogs import UCSFieldPicker

    window.resize(1280, 740)
    window._open_ucs()
    assert window.ucsBrowser.tabs.currentIndex() == 1 and window.ucsBrowser.isVisible()
    editor = app_module.MetadataEditorDialog([str(tmp_path / "one.wav")], window.db, window)
    editor.fields["artist"].setText("Foley")
    editor.fields["category"].setText("Custom")
    initial = window._filters

    def pick(dialog):
        dialog.show()
        view = dialog.catalog
        view.search.setText("武器 护甲")
        parent = view.items["WEAPONS"]
        assert not parent.isHidden() and parent.text(0) == "WEAPONS"
        view.tree.setCurrentItem(parent)
        assert not dialog.apply.isEnabled()
        armor = parent.child(0)
        assert not armor.isHidden() and armor.text(0).split() == ["ARMOR", "WEAPArmr"]
        view.tree.setCurrentItem(armor)
        assert dialog.apply.isEnabled()
        parent.setExpanded(False)
        assert not dialog.apply.isEnabled()
        parent.setExpanded(True)
        view.search.setText("no such subcategory")
        assert not dialog.apply.isEnabled() and not dialog.selection()
        view.search.setText("WEAPArmr")
        view.tree.setCurrentItem(armor)
        for check in dialog.checks.values():
            check.setChecked(False)
        assert not dialog.apply.isEnabled()
        for key in ("subcategory", "cateid"):
            dialog.checks[key].setChecked(True)
        assert dialog.apply.isEnabled()
        dialog.apply.click()
        return dialog.result()

    monkeypatch.setattr(UCSFieldPicker, "exec", pick)
    editor.ucs_button.click()
    assert editor.fields["artist"].text() == "Foley" and editor.fields["category"].text() == "Custom"
    assert editor.fields["subcategory"].text() == "ARMOR" and editor.fields["cateid"].text() == "WEAPArmr"
    assert editor.modes["subcategory"].currentData() == "Replace" and not editor.changed
    assert window._filters == initial and not window.ucsBrowser.search.text()
    editor.reject()


def test_ucs_batch_stages_fields_and_reports_partial_writes(window, app_module, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    from soundexplorer_core.metadata import read_audio_metadata
    from soundexplorer_ui.dialogs import UCSFieldPicker

    first = tmp_path / "one.wav"
    missing = tmp_path / "missing.wav"
    sf.write(first, np.zeros(2400), 48000)
    for path in (first, missing):
        window.db.upsert(sample(path))
    reports = []
    monkeypatch.setattr(app_module.QMessageBox, "exec", lambda box: reports.append(box.detailedText()))
    editor = app_module.MetadataEditorDialog([str(first), str(missing)], window.db, window)
    editor.show()

    def pick(dialog):
        dialog.show()
        view = dialog.catalog
        view.search.setText("WEAPArmr")
        view.tree.setCurrentItem(view.items["WEAPONS"].child(0))
        dialog.apply.click()
        return dialog.result()

    monkeypatch.setattr(UCSFieldPicker, "exec", pick)
    editor.modes["category"].setCurrentIndex(editor.modes["category"].findData("Clear"))
    editor.ucs_button.click()
    assert not editor.changed and not read_audio_metadata(first).category
    assert editor._validate() == {key: "Fill blanks" for key in ("category", "subcategory", "cateid")}
    editor._apply()
    assert editor.changed and "1 of 2 files written" in editor.write_summary
    assert "1 error" in editor.write_summary and len(reports) == 1 and str(missing) in reports[0]
    metadata = read_audio_metadata(first)
    assert (metadata.category, metadata.sub_category, metadata.cat_id) == ("WEAPONS", "ARMOR", "WEAPArmr")


def test_failed_preview_clears_selection_and_retry_uses_current_file(window, tmp_path, monkeypatch, preview_output):
    import numpy as np
    import soundfile as sf

    first, second = tmp_path / "first.wav", tmp_path / "second.wav"
    sf.write(first, np.zeros(4800), 48000)
    window.db.upsert_many([sample(first), sample(second)])
    window._settings["auto_play"] = False
    window._refresh()
    wait_results(window, 2)
    play = MagicMock()
    monkeypatch.setattr(window.player, "play", play)
    window.tbl.setCurrentCell(0, COL_FILENAME)
    until(lambda: window.infoPanel.path == str(first))
    window.wav.select_frames(100, 1100)
    window.tbl.setCurrentCell(1, COL_FILENAME)
    until(lambda: window.wav.retry.isVisible())
    assert not window.player.ok and not window._loaded_fp and not window.wav._src_path
    assert not window.wav.timeline.selection and not window.infoPanel.path
    window._toggle_play()
    window._spot(0.5)
    play.assert_not_called()
    error = window.feedback.currentMessage()
    assert error
    sf.write(second, np.zeros(9600), 48000)
    window.wav.retry.click()
    until(lambda: window.infoPanel.path == str(second))
    assert window.feedback.currentMessage() != error and not window.wav.retry.isVisible()
    assert window.wav._src_path == str(second) and window.player.frames == 9600
    play.assert_called_once()


def test_selection_independent_mark_path_space_and_slider_drag(window, app_module, tmp_path, monkeypatch, preview_output):
    import numpy as np
    import soundfile as sf
    from PySide6.QtCore import QPoint

    window.resize(1280, 720)
    window._settings["auto_play"] = False
    window.progressRow.show()
    first, other = tmp_path / "one.wav", tmp_path / "two.wav"
    sf.write(first, np.zeros(48000), 48000)
    window.db.upsert_many([sample(first, 1), sample(other)])
    window._refresh()
    wait_results(window, 2)
    window.tbl.setCurrentCell(0, COL_FILENAME)
    until(lambda: window.infoPanel.path == str(first))
    mark = window.tbl.model().index(1, app_module.COL_MARK)
    QTest.mouseClick(window.tbl.viewport(), Qt.LeftButton, pos=window.tbl.visualRect(mark).center())
    assert app_module.normalize_path(other) in window.coldb.get_favorites()
    assert window.tbl.get_selected_paths() == [str(first)]
    play = MagicMock()
    monkeypatch.setattr(window.player, "play", play)
    path = window.infoPanel._readers["Full path"]
    path.setFocus()
    QTest.keyClick(path, Qt.Key_Space)
    play.assert_called_once()
    play.reset_mock()
    slider = window.sld
    start = QPoint(slider.width() // 4, slider.height() // 2)
    end = QPoint(slider.width() * 3 // 4, slider.height() // 2)
    QTest.mousePress(slider, Qt.LeftButton, pos=start)
    QTest.mouseMove(slider, end)
    QTest.mouseRelease(slider, Qt.LeftButton, pos=end)
    play.assert_called_once()
    assert 35000 <= play.call_args.args[0] <= 37000
    QTest.keyClick(slider, Qt.Key_End)
    assert play.call_args.args[0] == 47999


def test_sidebar_motion_can_reverse_and_restores_manual_sizes(window, monkeypatch):
    from PySide6.QtWidgets import QStyle, QStyleOptionButton

    from soundexplorer_ui import motion
    from soundexplorer_ui.workspace import remember_sidebar

    window.resize(1320, 680)
    wait_results(window, 0)
    monkeypatch.setattr(motion, "system_reduces_motion", lambda: False)
    window._settings["reduce_motion"] = False
    splitter = window.sbSplit
    splitter.setSizes([180, 270, 182, 128])
    remember_sidebar(window)
    original = splitter.sizes()
    button = window.sectionButtons[1]
    QTest.mouseClick(button, Qt.LeftButton)
    animation = window._sidebar_animation
    animation.setCurrentTime(45)
    mid = splitter.sizes()[1]
    assert 40 < mid < original[1] and window.folderTree.isVisible()
    option = QStyleOptionButton()
    button.initStyleOption(option)
    assert not option.state & QStyle.State_On
    QTest.mouseClick(button, Qt.LeftButton)
    assert abs(splitter.sizes()[1] - mid) <= 1
    until(lambda: window._sidebar_animation is None)
    assert splitter.sizes() == original
    for control in window.sectionButtons:
        control.click()
    window._sidebar_animation.setCurrentTime(50)
    assert splitter.y() == 0
    until(lambda: window._sidebar_animation is None)
    assert all(size <= 42 for size in splitter.sizes())
    saved = window._gather_layout()
    window.sectionButtons[2].click()
    window._sidebar_animation.setCurrentTime(50)
    assert splitter.y() == 0
    assert window._apply_layout(saved) and window._sidebar_animation is None
    assert window.colList.isHidden()
    window._settings["reduce_motion"] = True
    for control in window.sectionButtons:
        control.click()
        assert window._sidebar_animation is None
    assert window._sidebar_sizes == original
    for current, saved_size in zip(splitter.sizes(), original):
        assert abs(current - saved_size * sum(splitter.sizes()) / sum(original)) <= 1


def test_sidebar_collapse_and_responsive_layout_preferences(window):
    window.resize(930, 570)
    wait_results(window, 0)
    assert window.infoPanel.isHidden()
    assert window._gather_layout()["show_info_panel"]
    window.bToggleInfo.click()
    assert window.infoPanel.isVisible()
    window.sectionButtons[1].click()
    until(window.folderTree.isHidden)
    assert window.folderTree.isHidden() and window.colList.isVisible()
    window.vSplit.setSizes([205, 230])
    window.vSplit.splitterMoved.emit(205, 1)
    saved = window._gather_layout()
    window._reset_layout()
    assert window._apply_layout(saved)
    assert window.folderTree.isHidden() and window.infoPanel.isVisible()
    assert window._manual_wave_height
    window.resize(1280, 720)
    QApplication.processEvents()
    assert window.infoPanel.isVisible()
    window.resize(930, 570)
    QApplication.processEvents()
    assert window.infoPanel.isHidden()
    window.resize(1280, 720)
    QApplication.processEvents()
    assert window.infoPanel.isVisible()


def test_independent_library_after_rename_and_scoped_folder_removal(window, app_module, tmp_path, monkeypatch):
    from soundexplorer_ui.dialogs import LibraryDialog

    original = window._lib_name
    folder = tmp_path / "FX_!%"
    target = folder / "hits"
    nested = target / "soft"
    sibling = folder / "hits2"
    window.db.add_scan_root(folder)
    window.db.add_scan_root(nested)
    window.db.upsert_many([sample(directory / "test.wav") for directory in (target, nested, sibling)])
    assert window.db.folder_file_count(target) == 2
    window.db.remove_scan_root(target)
    assert window.db.get_scan_roots() == [str(folder)]
    assert window.db.total_count() == 1 and window.db.get_by_path(str(sibling / "test.wav"))
    window._on_tab_lock_toggle(0)
    manager = LibraryDialog(window.dbmgr, original, window)
    monkeypatch.setattr(app_module.QInputDialog, "getText", lambda *a, **k: ("Foley", True))
    manager.bR.click()
    manager.reject()
    assert window._lib_name == "Foley" and window._active_tab.lib_name == "Foley"
    assert window._settings["locked_tabs"][0]["lib_name"] == "Foley"
    other = window.dbmgr.create(original)
    try:
        assert other.path != window.db.path and other.total_count() == 0
    finally:
        other.conn.close()
    monkeypatch.setattr(app_module.QMessageBox, "question", lambda *a: app_module.QMessageBox.Yes)
    assert window._delete_library(original)
    assert window.db.total_count() == 1 and window.dbmgr.list_libs() == ["Foley"]


def test_live_tab_title_custom_label_and_first_collection(window, app_module, tmp_path, monkeypatch):
    wait_results(window, 0)
    window.inp.setText("glass")
    assert window.tabBar.tabText(0) == "Search: glass"
    window.inp.clear()
    assert window.tabBar.tabText(0) == window._lib_name
    window.tabBar.setTabText(0, "Footsteps")
    window._on_tab_renamed(0, "Footsteps")
    window.inp.setText("boot")
    window._on_search_committed("boot")
    assert window.tabBar.tabText(0) == "Footsteps"
    assert window._active_tab.restore(window._active_tab.serialize()).custom_label
    monkeypatch.setattr(app_module.QInputDialog, "getText", lambda *a: ("Favorites", True))
    window._add_paths_to_collection([str(tmp_path / "boot.wav")])
    assert window.colList.count() == 1
    assert window.coldb.get_collection_count(window.colList.item(0).data(Qt.UserRole)) == 1
    wait_results(window, 0)
    until(lambda: window.histList.count() == 1)
    monkeypatch.setattr(app_module.QMessageBox, "question", lambda *a: app_module.QMessageBox.No)
    window._clear_history()
    assert window.histList.count() == 1


def test_bridge_save_access_and_test_only_applies_permissions(window, app_module, monkeypatch):
    from concurrent.futures import Future

    from PySide6.QtWidgets import QCheckBox

    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    saved = MagicMock(return_value=True)
    hub = MagicMock()
    hub.server.isListening.return_value = False
    reply = Future()
    reply.set_result({"project_name": "Demo", "tracks": [1, 2]})
    hub.probe_bridge.return_value = reply
    monkeypatch.setattr(window, "automation", hub)
    monkeypatch.setattr(window, "_configure_automation", lambda: setattr(hub.server.isListening, "return_value", True))
    dialog = app_module.SettingsDialog(window._settings, window, persist=saved)
    dialog.nav.setCurrentRow(7)
    dialog.show()
    assert not dialog.bridge_test.isEnabled()
    boxes = {b.text(): b for b in dialog.findChildren(QCheckBox)}
    boxes["Enable agent connections"].click()
    boxes["Connect to REAPER"].click()
    dialog.chkAuto.toggle()
    assert "Save" in dialog.pending_note.text() and dialog.connection_note.text() == "Offline"
    saved.assert_not_called()
    dialog.bridge_test.click()
    until(lambda: "Demo" in dialog.bridge_summary.text())
    assert saved.call_args.args[0]["mcp_enabled"] and saved.call_args.args[0]["mcp_reaper"]
    assert saved.call_args.args[0]["auto_play"] != dialog.chkAuto.isChecked()
    assert dialog.isVisible() and dialog.pending_note.isHidden()
    dialog.reject()


def test_editor_cancel_button_and_report(window, app_module, tmp_path, monkeypatch):
    from threading import Event

    import numpy as np
    import soundfile as sf
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QProgressDialog, QPushButton

    from soundexplorer_core.metadata import read_audio_metadata, write_metadata
    from soundexplorer_services import file_tasks

    gate = Event()
    paths = [tmp_path / "first.wav", tmp_path / "second.wav"]
    for p in paths:
        sf.write(p, np.zeros(4800), 48000)
        window.db.upsert(sample(p))

    def delayed(path, patch, *, expected_stat):
        gate.wait(3)
        return write_metadata(path, patch, expected_stat=expected_stat)

    monkeypatch.setattr(file_tasks, "write_metadata", delayed)
    editor = app_module.MetadataEditorDialog(list(map(str, paths)), window.db, window)
    editor.show()
    editor.fields["artist"].setText("New artist")
    reports = []
    monkeypatch.setattr(app_module.QMessageBox, "exec", lambda self: reports.append(self.informativeText()))

    def click_cancel():
        progress = editor.findChild(QProgressDialog)
        if progress and progress.isVisible():
            progress.findChild(QPushButton).click()
        gate.set()

    QTimer.singleShot(450, click_cancel)
    editor._apply()
    assert editor.changed and len(reports) == 1 and "1 unprocessed" in reports[0]
    assert [read_audio_metadata(p).artist for p in paths] == ["New artist", ""]


def test_pointer_motion_interrupt_and_system_preferences(window, monkeypatch):
    from PySide6.QtCore import QAbstractAnimation

    from soundexplorer_ui import motion

    monkeypatch.setattr(motion, "system_reduces_motion", lambda: False)
    window.activateWindow()
    wait_results(window, 0)
    for trigger, panel in ((window.bSidebar, window.sidebar), (window.bToggleInfo, window.infoPanel)):
        trigger.setChecked(False)
        QTest.mouseClick(trigger, Qt.LeftButton)
        assert panel.isVisible() and panel.graphicsEffect() is not None
        QTest.mouseClick(trigger, Qt.LeftButton)
        assert not panel.isVisible() and panel.graphicsEffect() is None
        QTest.mouseClick(trigger, Qt.LeftButton)
        until(lambda: panel.graphicsEffect() is None)
        trigger.setChecked(False)
        trigger.setFocus()
        QTest.keyClick(trigger, Qt.Key_Return)
        assert panel.isVisible() and panel.graphicsEffect() is None
        trigger._target(1.0)
        assert trigger._hover.state() == QAbstractAnimation.Running
        trigger._target(0.0)
        until(lambda: trigger._hover.state() == QAbstractAnimation.Stopped)
        assert trigger._level == 0
    for preference, theme, system in [(True, "dark", False), (False, "contrast", False), (False, "light", True)]:
        window._settings.update(theme=theme, reduce_motion=preference)
        monkeypatch.setattr(motion, "system_reduces_motion", lambda flag=system: flag)
        window.bSidebar.setChecked(False)
        QTest.mouseClick(window.bSidebar, Qt.LeftButton)
        assert window.sidebar.graphicsEffect() is None and window.sidebar.isVisible()
        window.bSidebar._target(1.0)
        assert window.bSidebar._hover.state() == QAbstractAnimation.Stopped
    assert window.wav.graphicsEffect() is None and window.bPlay.graphicsEffect() is None


@pytest.fixture
def first_frame_window(app_module, monkeypatch):
    from threading import current_thread
    from types import SimpleNamespace

    from soundexplorer_services import gpu_analysis

    monkeypatch.setattr(gpu_analysis, "os", SimpleNamespace(name="nt"))
    initialize = MagicMock(side_effect=current_thread)
    monkeypatch.setattr(gpu_analysis.GpuAnalysis, "_initialize", initialize)
    win = app_module.MainWindow()
    win._work.resume_timer.stop()
    until(lambda: not win._search._busy)
    win.setUpdatesEnabled(False)
    win.show()
    QApplication.processEvents()
    yield win, initialize
    win.close()
    QApplication.processEvents()


def test_first_paint_starts_gpu_during_search_and_recovery(first_frame_window, monkeypatch):
    from threading import current_thread

    win, initialize = first_frame_window
    work = win._work
    gpu = work.gpu_analysis
    work.recovery_ready(work.recovery_token, [])
    assert not work._gpu_idle.isActive() and gpu._startup is None
    monkeypatch.setattr(win._search, "request_recovery", MagicMock())
    work.resume()
    monkeypatch.setattr(win._search, "_busy", True)
    win.setUpdatesEnabled(True)
    win.repaint()
    assert gpu._startup is None
    until(lambda: gpu._startup is not None and gpu._startup.done())
    assert work._recovery_pending and win._search._busy
    assert gpu._startup.result() is not current_thread()
    work.recovery_ready(work.recovery_token, [])
    win.repaint()
    QApplication.processEvents()
    assert not work._gpu_idle.isActive()
    initialize.assert_called_once_with()


def test_first_result_paint_advances_warmup_even_when_import_is_queued(first_frame_window, tmp_path, monkeypatch):
    window, initialize = first_frame_window
    work = window._work
    monkeypatch.setattr(window._search, "_busy", True)
    window.setUpdatesEnabled(True)
    window.repaint()
    assert work._gpu_frame.isActive() and work._gpu_frame.interval() > 0
    window.tbl.set_rows(rows(1))
    window.tbl.viewport().repaint()
    assert work._gpu_frame.isActive() and work._gpu_frame.interval() == 0
    monkeypatch.setattr(window._work, "_dispatch", MagicMock())
    work.start_scan([str(tmp_path)])
    assert work._scan_queue and work.gpu_analysis.needs_warmup()
    until(lambda: initialize.called)
    assert work._gpu_frame is None
    initialize.assert_called_once_with()


@pytest.mark.parametrize("action", ["disable", "close"])
def test_first_paint_warmup_can_be_cancelled_before_dispatch(first_frame_window, action):
    window, initialize = first_frame_window
    work = window._work
    window.setUpdatesEnabled(True)
    window.repaint()
    assert work._gpu_frame.isActive()
    if action == "disable":
        work.set_gpu_enabled(False)
    else:
        window.close()
    QApplication.processEvents()
    assert work._gpu_frame is None
    initialize.assert_not_called()


@pytest.fixture
def idle_gpu(window, monkeypatch):
    from types import SimpleNamespace

    from soundexplorer_services import gpu_analysis

    work = window._work
    assert work.gpu_analysis._startup is None and not work._gpu_idle.isActive()
    work.resume_timer.stop()
    monkeypatch.setattr(gpu_analysis, "os", SimpleNamespace(name="nt"))
    initialize = MagicMock()
    monkeypatch.setattr(work.gpu_analysis, "_initialize", initialize)
    return initialize


def test_idle_gpu_waits_for_recovery_search_and_audition(window, idle_gpu, monkeypatch):
    work = window._work
    until(lambda: not window._search._busy)
    monkeypatch.setattr(window._search, "request_recovery", MagicMock())
    work.resume()
    work.set_gpu_enabled(True)
    work.recovery_ready(work.recovery_token - 1, [])
    assert not work._gpu_idle.isActive()
    work.recovery_ready(work.recovery_token, [])
    assert work._gpu_idle.isActive() and work.gpu_analysis.needs_warmup()

    for target, field in ((window._search, "_busy"), (window.player, "_playing"), (window._preview, "pending")):
        with monkeypatch.context() as busy:
            busy.setattr(target, field, True)
            work._gpu_idle.stop()
            work._warm_gpu_when_idle()
            assert work._gpu_idle.isActive() and work.gpu_analysis.needs_warmup()

    until(lambda: work.gpu_analysis._startup is not None and work.gpu_analysis._startup.done())
    assert not work._gpu_idle.isActive()
    # A completed attempt, including an unavailable device, is not retried.
    work.start_analysis()
    assert not work._gpu_idle.isActive()
    idle_gpu.assert_called_once_with()


def test_idle_gpu_waits_for_resumed_cpu_only_clip(window, idle_gpu, tmp_path, app_module):
    import numpy as np
    import soundfile as sf

    work = window._work
    audio = tmp_path / "short.wav"
    sf.write(audio, np.zeros(4800, dtype=np.float32), 48000)
    app_module.Scanner(str(audio), window.db).run()
    work.recovery_ready(work.recovery_token, [])
    assert work.analysis is not None and not work._gpu_idle.isActive()
    work._warm_gpu_when_idle()
    assert work.gpu_analysis.needs_warmup()
    until(lambda: work.analysis is None)
    assert window.db.get_by_path(str(audio))["analysis_state"] == "ready"
    until(lambda: idle_gpu.called)
    idle_gpu.assert_called_once_with()


def test_idle_gpu_yields_to_scan_and_cancels_on_disable_and_close(window, idle_gpu, tmp_path, monkeypatch):
    work = window._work
    work.resume()
    until(work._gpu_idle.isActive)
    with monkeypatch.context() as queue:
        queue.setattr(work, "_dispatch", MagicMock())
        work.start_scan([str(tmp_path)])
    assert work._scan_queue and not work._gpu_idle.isActive()
    work._warm_gpu_when_idle()
    assert work.gpu_analysis.needs_warmup()
    work._scan_queue.clear()
    work.start_analysis()
    assert work._gpu_idle.isActive()
    work.set_gpu_enabled(False)
    work.start_analysis()
    assert not work._gpu_idle.isActive()
    work.set_gpu_enabled(True)
    assert work._gpu_idle.isActive()
    window.close()
    assert not work._gpu_idle.isActive()
    idle_gpu.assert_not_called()


def test_gpu_analysis_defaults_on_and_applies_only_on_save(window, app_module, monkeypatch):
    from PySide6.QtWidgets import QDialog

    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    assert app_module.load_config()["enable_gpu_analysis"] is True
    change = MagicMock(wraps=window._work.gpu_analysis.set_enabled)
    monkeypatch.setattr(window._work.gpu_analysis, "set_enabled", change)

    def edit(dialog):
        assert dialog.chkGpuAnalysis.isChecked() is expected
        dialog.chkGpuAnalysis.setChecked(not expected)
        if save:
            dialog.accept()
            return dialog.result()
        return QDialog.Rejected

    monkeypatch.setattr(app_module.SettingsDialog, "exec", edit)
    expected = True
    save = False
    window._open_settings()
    change.assert_not_called()
    save = True
    for expected in (True, False):
        window._open_settings()
        change.assert_called_with(not expected)
        assert app_module.load_config()["enable_gpu_analysis"] is not expected


def test_reduce_motion_migrates_legacy_setting(app_module, monkeypatch):
    from soundexplorer_services.preferences import Preferences

    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    store = Preferences(app_module.RUNTIME_PATHS)
    path = store.paths.config_file
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(dict(show_glow_effect=False, another_pref="saved")))
    cfg = store.load_config()
    assert cfg["reduce_motion"] is True
    dialog = app_module.SettingsDialog(cfg, persist=store.save_config)
    assert dialog.chkReduceMotion.isChecked()
    dialog.chkReduceMotion.setChecked(False)
    dialog.accept()
    assert not store.load_config()["reduce_motion"]
    saved = json.loads(path.read_text())
    assert "show_glow_effect" not in saved and saved["another_pref"] == "saved"


def test_workspace_focus_keys_and_menus(window, monkeypatch):
    from PySide6.QtCore import QAbstractAnimation, QPropertyAnimation
    from PySide6.QtWidgets import QMenu, QPushButton

    from soundexplorer_ui import motion

    monkeypatch.setattr(motion, "system_reduces_motion", lambda: False)
    window.resize(1280, 720)
    window.activateWindow()
    wait_results(window, 0)
    window.inp.setFocus()
    until(window.inp.hasFocus)
    QTest.keyClick(window.inp, Qt.Key_Alt)
    assert window.inp.hasFocus() and not QApplication.activePopupWidget()
    QTest.keyClick(window.inp, Qt.Key_Tab)
    assert window.bRandom.hasFocus()
    QTest.keyClick(window.bRandom, Qt.Key_Tab)
    assert window.bFilters.hasFocus()
    QTest.keyClick(window.bFilters, Qt.Key_Backtab)
    assert window.bRandom.hasFocus()
    QTest.keyClick(window.bRandom, Qt.Key_Backtab)
    assert window.inp.hasFocus()
    QTest.keyClick(window.inp, Qt.Key_Escape)
    assert window.tbl.hasFocus()
    QTest.keyClick(window.tbl, Qt.Key_Tab)
    assert window.zoomSld.hasFocus()
    QTest.keyClick(window.zoomSld, Qt.Key_Tab)
    assert window.bPlay.hasFocus()
    window.bLoop.setFocus()
    QTest.keyClick(window.bLoop, Qt.Key_Return)
    assert window.bLoop.isChecked()
    previous = MagicMock()
    monkeypatch.setattr(window.regions, "previous", previous)
    window.volSld.setFocus()
    window.volSld.setValue(82)
    QTest.keyClick(window.volSld, Qt.Key_Left)
    assert window.volSld.value() == 81
    previous.assert_not_called()
    trigger = window.titleBar.findChildren(QPushButton, "menuTrigger")[0]
    menu = trigger.findChild(QMenu)
    animation = menu.findChild(QPropertyAnimation)
    trigger.setFocus()
    QTest.keyClick(trigger, Qt.Key_Return)
    until(menu.isVisible)
    assert menu.activeAction() and animation.state() == QAbstractAnimation.Stopped
    QTest.keyClick(menu, Qt.Key_Escape)
    until(lambda: not menu.isVisible())
    assert trigger.hasFocus()
    QTest.mouseClick(trigger, Qt.LeftButton)
    assert menu.isVisible() and animation.state() == QAbstractAnimation.Running
    QTest.keyClick(menu, Qt.Key_Escape)
    assert menu.windowOpacity() == 1.0 and animation.state() == QAbstractAnimation.Stopped


def test_ime_preedit_suppresses_commands_and_stale_suggestions(window):
    from PySide6.QtGui import QInputMethodEvent

    inp = window.inp
    window.activateWindow()
    inp.setFocus()
    until(inp.hasFocus)
    inp.setText("door")
    inp._popup.show_suggestions("door", ["door bell", "door heavy"])
    assert inp._popup.isVisible()
    before = inp._token
    commits = []
    inp.searchCommitted.connect(commits.append)
    window.spaceShortcut._toggle = MagicMock()
    QApplication.sendEvent(inp, QInputMethodEvent("jin shu", []))
    assert inp.composing and not inp._popup.isVisible()
    inp.show_matches(before, ["door panel"])
    for key in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Tab, Qt.Key_Down, Qt.Key_Escape):
        QTest.keyClick(inp, key)
    assert inp.hasFocus() and not commits and inp.text() == "door" and inp.composing
    window.spaceShortcut._toggle.assert_not_called()
    committed = QInputMethodEvent()
    committed.setCommitString("金属")
    QApplication.sendEvent(inp, committed)
    assert not inp.composing and inp.text() == "door金属"
    inp._popup.show_suggestions(inp.text(), ["door金属重击"])
    QTest.keyClick(inp, Qt.Key_Escape)
    assert inp.hasFocus() and not inp._popup.isVisible()
    QTest.keyClick(inp, Qt.Key_Return)
    assert commits == ["door金属"] and window.tbl.hasFocus()


def test_accessibility_table_waveform_and_task_states(window, tmp_path, app_module):
    from PySide6.QtGui import QAccessible

    from soundexplorer_ui import chrome
    from soundexplorer_ui.results import COL_BRIGHTNESS, COL_MARK

    wait_results(window, 0)
    for label, description, text in (
        (window.cnt, "Search result count", "12 files"),
        (window.lPos, "Position", "00:01.234"),
        (window.lDur, "Duration", "00:12.345"),
    ):
        interface = QAccessible.queryAccessibleInterface(label)
        assert interface.text(QAccessible.Name) == label.text()
        label.setText(text)
        assert interface.text(QAccessible.Name) == text
        assert interface.text(QAccessible.Description) == description
    path = tmp_path / ("金属_长路径_" * 18 + "Take_029.wav")
    entry = sample(path)
    table = window.tbl
    table.set_rows([entry])
    table.set_playing_path(str(path))
    model = table.model()

    def value(col):
        return model.index(0, col).data(Qt.AccessibleTextRole)

    assert value(COL_MARK) == "Unmarked"
    assert value(COL_BRIGHTNESS) == "20.0%"
    window._marked_paths.add(app_module.normalize_path(str(path)))
    assert value(COL_MARK) == "Marked"
    interface = QAccessible.queryAccessibleInterface(table)
    assert interface.role() == QAccessible.Role.Table
    cells = [interface.child(i) for i in range(interface.childCount())]
    assert any(
        cell.text(QAccessible.Name) == "Playing, " + path.name and cell.text(QAccessible.Description) == str(path)
        for cell in cells
        if cell
    )
    table.set_playing_path("")
    assert value(COL_FILENAME) == path.name
    window.wav.load_summary([[0.2, -0.3]], 48000, 1, str(path))
    window.wav.select_frames(1200, 3600)
    wave = QAccessible.queryAccessibleInterface(window.wav)
    assert wave.text(QAccessible.Name) == "Waveform"
    assert "2,400 frames" in wave.text(QAccessible.Description)
    window.wav.clear_selection()
    assert "No selection" in wave.text(QAccessible.Description)
    task = window.task
    owner = MagicMock()
    task.report(owner, "Discovering… 892 files", 892, 0)
    assert task.progress.isHidden() and "892" in task.text.accessibleName()
    task.report(owner, "Indexing 100/892", 100, 892)
    assert task.progress.isVisible() and task.progress.value() == 100 and task.progress.maximum() == 892
    assert QAccessible.queryAccessibleInterface(task.progress).text(QAccessible.Name) == "Indexing 100/892"
    assert not hasattr(window, "_window_glow") and not hasattr(window.inp, "_glow_timer")
    assert chrome.QAccessibleAnnouncementEvent(task, "Ready").message() == "Ready"


@pytest.mark.parametrize("size", [9, 13, 18])
def test_dense_workspace_tasks_and_long_text(window, tmp_path, size):
    window.resize(930, 570)
    window._settings.update(font_size=size, theme="contrast")
    window._apply_theme()
    wait_results(window, 0)
    window.tbl.set_rows([sample(tmp_path / ("冰裂声_" * 26 + f"Take_{i:03}.wav")) for i in range(18)])
    window.searchNotice.hide()
    window.bClearFilters.show()
    window.task.report(MagicMock(), "Indexing 128/256", 128, 256)
    window.feedback.showMessage("Waiting for storage")
    for _ in range(6):
        QApplication.processEvents()
    assert window.tbl.viewport().height() >= window.tbl.rowHeight(0) * 2
    assert window.wav.height() >= window.wav.minimumHeight()
    assert window.width() <= 930 and window.height() <= 570
    assert window.task.cancel.isVisible()
    assert not window.grab().isNull()


def test_esc_rename_and_filter_alt_focus(window):
    from soundexplorer_ui.search_controls import FilterDialog

    window.activateWindow()
    wait_results(window, 0)
    tab = window.tabBar
    original = tab.tabText(0)
    tab._start_edit(0)
    assert tab._edit.accessibleName() == "Rename search tab"
    tab._edit.setText("取消重命名")
    QTest.keyClick(tab._edit, Qt.Key_Escape)
    assert tab._edit is None and tab.tabText(0) == original and tab.hasFocus()
    d = FilterDialog(window._filters, window)
    d.show()
    d.activateWindow()
    d.upper.setFocus()
    until(d.upper.hasFocus)
    QTest.keyClick(d.upper, Qt.Key_C, Qt.AltModifier)
    assert d.upper.hasFocus()
    QTest.keyClick(d.upper, Qt.Key_Escape)
    assert not d.isVisible() and not d.result()


def test_first_page_uses_same_snapshot_during_scan(window, tmp_path):
    from threading import Event

    from soundexplorer_services.search import SearchRequest, run_search

    wait_results(window, 0)
    paths = [tmp_path / f"field_{i:04}.wav" for i in range(1007)]
    window.db.upsert_many(sample(p) for p in reversed(paths))
    request = SearchRequest((window.db.path,), text="field")
    pages = []

    def during_scan(page):
        pages.append(page)
        window.db.upsert(sample(tmp_path / "field_0000_a.wav"))

    result = run_search(request, Event(), during_scan)
    assert len(pages) == 1
    assert len(pages[0].positions) == len(pages[0].sources) == len(pages[0].rows) == 500
    assert [row["path"] for row in pages[0].rows] == list(map(str, paths[:500]))
    assert [row["path"] for row in result.rows] == list(map(str, paths))
    assert len(run_search(request, Event()).rows) == 1008
    cancel = Event()
    assert run_search(request, cancel, lambda page: cancel.set()) is None


@pytest.mark.parametrize("choose_first", [False, True])
def test_page_completion_preserves_selection_and_history(window, tmp_path, monkeypatch, choose_first):
    from PySide6.QtCore import QPersistentModelIndex

    from soundexplorer_ui.results import TableSelection

    wait_results(window, 0)
    paths = [str(tmp_path / f"impact_{i:04}.wav") for i in range(751)]
    window.db.upsert_many(sample(Path(p)) for p in paths)
    monkeypatch.setattr(window, "_request_preview", MagicMock())
    observed = []

    def choose(generation, page):
        if choose_first:
            window.tbl.setCurrentCell(7, COL_FILENAME)
        observed.append((window.cnt.text(), QPersistentModelIndex(window.tbl.currentIndex())))

    window._search.firstPage.connect(choose)
    window.inp.setText("impact")
    window._refresh(selection=TableSelection((paths[720],), paths[720]), commit=True)
    wait_results(window, 751)
    assert len(observed) == 1 and observed[0][0] == "Searching…"
    assert window.tbl.get_selected_paths() == [paths[7 if choose_first else 720]]
    if choose_first:
        assert observed[0][1].isValid()
    assert len(window.search_history.recent(2)) == 1
    assert window.search_history.recent(1)[0][0] == "impact"
    window._search_first_page(window._search.generation - 1, None)
    assert len(window.tbl.model().rows) == 751


@pytest.mark.parametrize("override", [False, True])
def test_select_all_across_pages_and_during_first_page(window, tmp_path, monkeypatch, override):
    wait_results(window, 0)
    monkeypatch.setattr(window, "_request_preview", MagicMock())
    paths = [str(tmp_path / ("A" if index < 1000 else "B") / f"clip_{index:04}.wav") for index in range(2308)]
    window.db.upsert_many(sample(Path(path)) for path in paths)
    table = window.tbl
    observed = []

    def select_early(*_):
        QTest.keyClick(table, Qt.Key_A, Qt.ControlModifier)
        observed.append((table.rowCount(), table.selection_count()))
        if override:
            point = table.visualRect(table.model().index(5, COL_FILENAME)).center()
            QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=point)

    window._search.firstPage.connect(select_early)
    window._refresh()
    wait_results(window, len(paths))
    window._search.firstPage.disconnect(select_early)
    assert observed == [(500, 0)]
    assert table.get_selected_paths() == ([paths[5]] if override else paths)
    table.clearSelection()
    QTest.keyClick(table, Qt.Key_A, Qt.ControlModifier)
    assert table.selection_count() == len(paths) and table.get_selected_paths() == paths
    table.clearSelection()
    table.frozen.selectAll()
    assert table.selection_count() == len(paths)
    snapshot = table.snapshot()
    assert snapshot.paths == tuple(paths)
    assert 1500 not in table.model().rows._expanded
    table.clearSelection()
    table.restore_selection(snapshot)
    assert table.get_selected_paths() == paths
    window._folder_filter = str(tmp_path / "A")
    window._refresh()
    wait_results(window, 1000)
    assert not table.get_selected_paths()


@pytest.mark.parametrize("frozen", [True, False])
def test_right_click_loads_silently_then_left_click_plays(window, tmp_path, monkeypatch, preview_output, frozen):
    import numpy as np
    import soundfile as sf

    wait_results(window, 0)
    window._settings["auto_play"] = True
    monkeypatch.setattr(window.player, "_ensure_stream", lambda: True)
    window.player._output_sr = 48000
    window.player._output_ch = 2
    path = tmp_path / "right.wav"
    sf.write(path, np.zeros(4800, dtype=np.float32), 48000)
    window.db.upsert(sample(path))
    window._refresh()
    wait_results(window, 1)
    view = window.tbl.frozen if frozen else window.tbl
    point = view.visualRect(view.model().index(0, COL_FILENAME)).center()
    playing = []
    window.player.playbackStateChanged.connect(playing.append)
    QTest.mouseClick(view.viewport(), Qt.RightButton, pos=point)
    until(lambda: window._loaded_fp == str(path))
    assert True not in playing and not window.player.playing
    QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=point)
    until(lambda: window.player.playing)
    assert playing.count(True) == 1


def test_collection_and_favorites_wait_for_complete_results(window, tmp_path):
    from threading import Event

    from soundexplorer_core.storage import normalize_path
    from soundexplorer_services.search import SearchRequest, run_search

    wait_results(window, 0)
    paths = tuple(str(tmp_path / f"metal_{i:04}.wav") for i in range(510))
    window.db.upsert_many(sample(Path(p)) for p in paths)
    for options in (dict(collection=paths[::-1]), dict(favorites=frozenset(map(normalize_path, paths)))):
        publish = MagicMock()
        result = run_search(SearchRequest((window.db.path,), **options), Event(), publish)
        assert tuple(row["path"] for row in result.rows) == paths
        publish.assert_not_called()


def test_audio_cache_rejects_oversize_replacement_without_evicting_neighbors():
    import numpy as np

    from soundexplorer_services.workers import AudioCache

    cache = AudioCache(max_items=4, max_bytes=32)
    small = np.zeros(4, dtype="float32")
    cache.put("a.wav", small, 48000)
    cache.put("b.wav", small, 48000)
    cache.put("b.wav", np.ones(12, dtype="float32"), 48000)
    assert cache.get("a.wav")[0] is small
    assert cache.get("b.wav") is None
    assert cache._total == small.nbytes


def test_invalid_default_sample_rate_retries_same_device_and_reuses_stream(app_module, monkeypatch):
    sd = app_module.sd
    monkeypatch.setattr(sd, "query_devices", lambda *a, **kw: dict(default_samplerate=44100, max_output_channels=2))
    stream = MagicMock(spec=["start", "stop", "close"])
    factory = MagicMock(side_effect=[sd.PortAudioError("Invalid sample rate", -9997), stream])
    monkeypatch.setattr(sd, "OutputStream", factory)
    player = app_module.Player()
    player.configure_output(3, 512)
    try:
        assert player._ensure_stream()
        assert player._ensure_stream()
        assert [(x.kwargs["device"], x.kwargs["samplerate"]) for x in factory.call_args_list] == [
            (3, 44100),
            (3, 48000),
        ]
        assert player._output_sr == player.output_status()["rate"] == 48000
        player.set_device(4)
        factory.reset_mock()
        factory.side_effect = sd.PortAudioError("Device unavailable", -9985)
        assert not player._ensure_stream()
        factory.assert_called_once()
        assert player.output_status() is None
    finally:
        player.close()


def test_scan_timeout_protects_unreadable_root_until_reconnect(window, app_module, tmp_path, monkeypatch):
    import os

    import numpy as np
    import soundfile as sf

    wait_results(window, 0)
    db = window.db
    remote = tmp_path / "SFX_NAS"
    sub = remote / "foley"
    sub.mkdir(parents=True)
    local = tmp_path / "Local"
    local.mkdir()
    source = sub / "steps.wav"
    absent = local / "absent.wav"
    sf.write(source, np.zeros(4800), 48000)
    db.upsert_many([sample(source), sample(absent)])
    scandir = os.scandir

    def timeout(path):
        if path == str(sub):
            raise TimeoutError("share timed out")
        return scandir(path)

    def scan():
        job = app_module.Scanner([str(remote), str(local)], db)
        results = []
        job.done.connect(results.append)
        job.run()
        assert len(results) == 1
        return results[0]

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", timeout)
        first = scan()
    assert first["incomplete_roots"] == 1 and first["missing"] == 1
    assert [row["path"] for row in db.search("")] == [str(source)]
    assert db.incomplete_scan_roots() == [app_module.normalize_path(remote)]
    second = scan()
    assert second["updated"] == 1 and not second["failed"]
    assert db.incomplete_scan_roots() == []
    assert db.get_by_path(str(source))["duration"] == pytest.approx(0.1)


@pytest.mark.parametrize("folder", ["SFX_混合Case", "SFX_Étage"])
def test_recovery_preserves_indexed_paths_when_windows_folds_case(window, app_module, tmp_path, folder):
    import os

    import numpy as np
    import soundfile as sf

    wait_results(window, 0)
    root = tmp_path / folder
    root.mkdir()
    unchanged, changed = root / "Hit #1.wav", root / "Hit #2.wav"
    for path in (unchanged, changed):
        sf.write(path, np.zeros(4800), 48000)
    db = window.db

    def scan(roots, *, recovery=False):
        job = app_module.Scanner(roots, db, recovery=recovery)
        results = []
        job.done.connect(results.append)
        job.run()
        (report,) = results
        assert report["completed"] and not report["failed"] and not report["missing"]
        return report

    def identities():
        return [tuple(row) for row in db.conn.execute("SELECT id,path,is_missing FROM files ORDER BY id")]

    assert scan([str(root)])["updated"] == 2
    original = identities()
    db.begin_scan_sessions([str(root)], "interrupted")
    db.recover_interrupted_work()
    stamp = changed.stat()
    os.utime(changed, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
    recovered = scan(db.incomplete_scan_roots(), recovery=True)
    assert (recovered["updated"], recovered["skipped"]) == (1, 1)
    assert identities() == original
    assert not db.incomplete_scan_candidates()
    assert scan([str(root)])["skipped"] == 2
    if os.name == "nt":
        assert scan([str(root).lower(), str(root)])["skipped"] == 2
        assert scan([str(unchanged.with_name("HIT #1.wav"))])["skipped"] == 1
        assert (
            db.get_by_path(str(unchanged))["last_seen_scan"]
            == db.conn.execute(
                "SELECT scan_id FROM scan_sessions WHERE root=?", (app_module.normalize_path(unchanged),)
            ).fetchone()[0]
        )
    assert db.get_scan_roots() == [str(root)]
    assert identities() == original


def test_scan_matches_literal_folder_and_preserves_failed_probe(window, app_module, tmp_path):
    wait_results(window, 0)
    root = tmp_path / "SFX_100%!"
    root.mkdir()
    bad = root / "damaged.wav"
    bad.write_bytes(b"broken")
    sibling = tmp_path / "SFXx100test!" / "other.wav"
    missing = root / "missing.wav"
    window.db.upsert_many([sample(p) for p in (bad, sibling, missing)])
    job = app_module.Scanner([str(root)], window.db)
    results = []
    job.done.connect(results.append)
    job.run()
    assert results[0]["failed"] == 1 and results[0]["missing"] == 1
    assert {r["path"] for r in window.db.search("")} == {str(sibling), str(bad)}
    assert [r["path"] for r in window.db.search("", str(root))] == [str(bad)]


@pytest.mark.parametrize("mode", ["dark", "graphite"])
def test_result_label_cache_matches_native_text_and_releases_on_reset(window, app_module, monkeypatch, mode):
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QColor, QFont, QImage, QPainter
    from PySide6.QtWidgets import QStyle, QStyleOptionViewItem

    from soundexplorer_ui import delegates, theme
    from soundexplorer_ui.results import COL_DESCRIPTION, COL_RATE, LEFT_ALIGNMENT, RIGHT_ALIGNMENT

    window._settings["theme"] = mode
    window._apply_theme()
    divider = QColor("#303030" if mode == "graphite" else theme.colors.line)
    table = FileTable()
    table.setHorizontalHeaderLabels(app_module.MainWindow.COLS)
    model = table.model()
    data = dict(rows(1)[0], rate=48000, descr="Ocean 海浪 <b>long take</b>")
    model.set_rows([data])
    delegate = delegates.ResultDelegate(table, table)
    layouts = MagicMock(wraps=delegates.QTextLayout)
    monkeypatch.setattr(delegates, "QTextLayout", layouts)

    def render(column, width=155, selected=False):
        option = QStyleOptionViewItem()
        option.rect = QRect(2, 2, width, 29)
        option.font = table.font()
        if selected:
            option.state |= QStyle.State_Selected
        idx = model.index(0, column)
        image = QImage(400, 80, QImage.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(1.5)
        image.fill(QColor(theme.colors.surface))
        expected = image.copy()
        with QPainter(expected) as painter:
            painter.setClipRect(option.rect)
            if selected:
                painter.fillRect(option.rect, QColor(theme.result_selection))
            painter.fillRect(option.rect.left(), option.rect.bottom(), option.rect.width(), 1, divider)
            painter.setFont(theme.numeric_font(table) if column == COL_RATE else option.font)
            ink = theme.colors.ink
            if mode == "graphite":
                ink = "#f1f6e8" if selected else theme.colors.muted
            painter.setPen(QColor(ink))
            rect = option.rect.adjusted(6, 0, -6, 0)
            text = painter.fontMetrics().elidedText(model.display_text(data, column), Qt.ElideRight, rect.width())
            painter.drawText(rect, RIGHT_ALIGNMENT if column == COL_RATE else LEFT_ALIGNMENT, text)
        with QPainter(image) as painter:
            delegate.paint(painter, option, idx)
        assert image == expected

    for column in (COL_DESCRIPTION, COL_RATE):
        render(column)
        render(column, selected=True)
    assert layouts.call_count == 2
    render(COL_DESCRIPTION, 70)
    font = QFont(table.font())
    font.setPixelSize(19)
    table.setFont(font)
    render(COL_DESCRIPTION)
    assert layouts.call_count == 4
    for label in ("العربية 123", "Left\tRight", "Line\nbreak", "a" * 300):
        data["descr"] = label
        render(COL_DESCRIPTION)
    assert layouts.call_count == 4
    for i in range(270):
        data["descr"] = f"Category {i}"
        render(COL_DESCRIPTION)
    assert len(delegate._layouts) == 256
    model.set_rows([])
    assert not delegate._layouts


@pytest.mark.parametrize("mode", ["dark", "graphite"])
def test_mark_delegate_respects_theme_and_fractional_scale(window, app_module, monkeypatch, mode):
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QColor, QIcon, QImage, QPainter
    from PySide6.QtWidgets import QStyleOptionViewItem

    from soundexplorer_ui import theme
    from soundexplorer_ui.delegates import MarkDelegate
    from soundexplorer_ui.icons import icon
    from soundexplorer_ui.results import COL_MARK

    window._settings["theme"] = mode
    window._apply_theme()
    divider = QColor("#303030" if mode == "graphite" else theme.colors.line)
    table = FileTable()
    table.setHorizontalHeaderLabels(app_module.MainWindow.COLS)
    table.set_rows(rows(1))
    marked = set()
    delegate = MarkDelegate(marked, table)
    option = QStyleOptionViewItem()
    option.rect = QRect(4, 6, 30, 29)
    rect = QRect(0, 0, 18, 18)
    rect.moveCenter(option.rect.center())
    index = table.model().index(0, COL_MARK)
    for chosen, accent in ((False, "#00ffff"), (True, "#00ffff"), (True, "#ffa000")):
        if chosen:
            marked.add(app_module.normalize_path(table.model().rows[0]["path"]))
        monkeypatch.setattr(theme, "highlight", accent)
        for scale in (1.0, 1.25, 1.5, 2.0, 2.0):
            image = QImage(80, 80, QImage.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(scale)
            image.fill(QColor(theme.colors.surface))
            expected = image.copy()
            with QPainter(expected) as painter:
                painter.setRenderHint(QPainter.Antialiasing)
                painter.fillRect(option.rect.left(), option.rect.bottom(), option.rect.width(), 1, divider)
                icon("check_box" if chosen else "empty_box").paint(
                    painter, rect, Qt.AlignCenter, QIcon.Normal, QIcon.On if chosen else QIcon.Off
                )
            with QPainter(image) as painter:
                delegate.paint(painter, option, index)
            assert image == expected
    assert len(delegate._icons) == 2


def test_graphite_waveform_is_neutral_except_for_spectral_data_and_overlays(window):
    window._settings.update(theme="graphite", graphite_accent_color="#ff0000")
    window._apply_theme()
    wave = window.wav
    wave.load_summary([[0.55, -0.55]] * 120, 48000, 1)
    wave.set_pos(0.5)
    image = wave.grab().toImage()
    top = round(wave.ruler_height * image.devicePixelRatio())
    mid = (top + image.height()) // 2
    left, right = image.width() // 4, 3 * image.width() // 4
    for x in (left, right):
        assert image.pixelColor(x, top + 2).saturation() == 0
        assert image.pixelColor(x, mid).saturation() == 0
    assert image.pixelColor(left, mid).lightness() < image.pixelColor(right, mid).lightness()
    wave.set_analysis(regions=[(0.1, 0.4)])
    wave.timeline.select(28800, 43200)
    image = wave.grab().toImage()
    region = image.pixelColor(left, top + 2)
    selection = image.pixelColor(right, top + 2)
    assert region.saturation() > 0 and selection.saturation() > 0 and selection != region
    wave.set_analysis(colors=[(90, 140, 255)])
    assert wave._render_waveform_layer().toImage().pixelColor(right, mid - top).saturation() > 0


def test_list_waveform_geometry_follows_peaks_size_and_model_reset(window):
    delegate = window._wf_delegate
    peaks = [[0.25, -0.3], [0.8, -0.4]]
    lines = delegate._lines(5, peaks, 110, 30)
    assert delegate._lines(5, peaks, 110, 30) is lines
    resized = delegate._lines(5, peaks, 160, 30)
    assert resized[-1].x1() != lines[-1].x1()
    taller = delegate._lines(5, peaks, 160, 40)
    assert taller[-1].y2() != resized[-1].y2()
    updated = delegate._lines(5, peaks[::-1], 160, 40)
    assert updated[0].y1() != taller[0].y1()
    assert not delegate._lines(5, [], 160, 40)
    for width in (124, 244, 484, 724):
        transient = [[0.1, -0.1]] * 240
        transient[123] = [1, -1]
        lines = delegate._lines(6, transient, width, 40)
        assert [line.x1() for line in lines] == list(range(2, width - 2))
        assert min(line.y1() for line in lines) == 4 and max(line.y2() for line in lines) == 35
    for index in range(270):
        delegate._lines(index, peaks, 110, 30)
    assert len(delegate._geometry) == 256 and 0 not in delegate._geometry
    window.tbl.model().set_rows([])
    assert not delegate._geometry


def test_pending_thumbnails_follow_visible_rows_and_reset(app_module):
    from soundexplorer_ui.results import COL_WAVEFORM

    model = FileTableModel(app_module.MainWindow.COLS)
    data = rows(4)
    paths = [row["path"] for row in data]
    keys = [app_module.normalize_path(path) for path in paths]
    model.set_rows(data, sources=dict.fromkeys(keys, "first.db"))
    batches = []
    model.thumbnailRequested.connect(batches.append)
    for i in (0, 1, 1, 2):
        assert model.index(i, COL_WAVEFORM).data(Qt.UserRole) == []
    model.retain_pending(1, 2)
    model.update_path(paths[2], dict(data[2], waveform_data="[[0.5,-0.1]]"))
    until(lambda: len(batches) == 1)
    assert batches == [{"first.db": [paths[1]]}]
    assert model.thumbnail(model.rows[2]) == [[0.5, -0.1]]
    model.accept_thumbnails({keys[1]: [[0.8, -0.3]]})
    assert model.index(1, COL_WAVEFORM).data(Qt.UserRole) == [[0.8, -0.3]]
    assert model.thumbnail(data[0]) == []
    until(lambda: len(batches) == 2)
    assert batches[-1] == {"first.db": [paths[0]]}
    model.thumbnail(data[3])
    model.set_rows(data, sources=dict.fromkeys(keys, "second.db"))
    model.accept_thumbnails({keys[0]: [[1, 1]]})
    assert model.thumbnail(data[0]) == []
    until(lambda: len(batches) == 3)
    assert batches[-1] == {"second.db": [paths[0]]}


def test_autoplay_starts_after_load_before_inspector(window, monkeypatch):
    wait_results(window, 0)
    calls = []
    preview = object()
    monkeypatch.setattr(window, "_load", lambda p: calls.append(("load", p)) or True)
    monkeypatch.setattr(window.regions, "start", lambda: calls.append(("play", window._prepared)))
    monkeypatch.setattr(window.infoPanel, "show_file", lambda p, art: calls.append(("details", p)))
    window._preview.autoplay = True
    window._preview_ready(window._preview.generation - 1, preview)
    assert not calls
    window._preview_ready(window._preview.generation, preview)
    assert calls == [("load", preview), ("play", preview), ("details", preview)]


def test_scan_worker_scopes_snapshot_and_reuses_initialized_schema(window, tmp_path, app_module, monkeypatch):
    wait_results(window, 0)
    root = tmp_path / "SFX_100%!"
    child = root / "中文" / "a.wav"
    sibling = tmp_path / "SFXx100other!" / "b.wav"
    single = tmp_path / "one.wav"
    window.db.upsert_many(sample(path) for path in (child, sibling, single))
    normalize = app_module.normalize_path
    checks = MagicMock()
    monkeypatch.setattr(app_module.AudioDatabase, "_deduplicate_paths", checks)
    db = app_module.AudioDatabase(window.db.path, worker=True)
    try:
        checks.assert_not_called()
        assert db.conn is not window.db.conn
        assert set(db.scan_states([root, single])) == {normalize(child), normalize(single)}
        assert not db.scan_states([])
        assert len(db.scan_states()) == 3
    finally:
        db.conn.close()


def test_first_page_and_recovery_keep_network_library_on_normal_reads(window, monkeypatch):
    import sys
    from threading import Event

    from soundexplorer_services import search

    wait_results(window, 0)
    statements = []
    original = search.connect

    def tracked(*args, **kwargs):
        db = original(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(search, "connect", tracked)
    request = search.SearchRequest((window.db.path,))
    for remote in (True, False):
        monkeypatch.setattr(search, "is_network_path", lambda path: remote)
        statements.clear()
        result = search.run_search(request, Event(), lambda page: None)
        assert result.rows == []
        assert any("mmap_size" in sql for sql in statements) == (not remote and sys.maxsize > 2**32)
        statements.clear()
        window._search._recovery(window.db.path, -1, Event())
        assert any("mmap_size" in sql for sql in statements) == (not remote and sys.maxsize > 2**32)


def test_packed_result_keys_match_lookup_for_windows_and_legacy_paths(tmp_path):
    from soundexplorer_core.storage import normalize_path
    from soundexplorer_services.search import _result_path_key

    for path in (
        str(tmp_path / "field.wav"),
        r"D:\Library\FX\IMPACT_010.WAV",
        r"C:\Collected\SFX\..\Boom.wav",
        r"C:\SFX\\.\Lead.wav",
        r"C:\SFX.\Tone.wav",
        "C:\\SFX\\Tail.wav. ",
        "C:/Field/FX.wav",
        r"\\?\C:\Library\Door.wav",
        r"\\server\share\Door.wav",
        r"D:\採集\Áudio_İ.wav",
        r"D:\SFX\Sound.wav:stream",
        r"..\Relative.wav",
        *(f"C:\\SFX\\{name}" for name in ("NUL", "PRN", "aux", "con", "CONOUT$", "COM1.wav", "LPT2 .wav")),
    ):
        assert _result_path_key(path) == normalize_path(path)


def test_sparse_fts_uses_matches_and_broad_fts_keeps_the_ordered_page(window, tmp_path):
    from soundexplorer_services.search import PAGE_SIZE

    wait_results(window, 0)
    window.db.upsert_many(
        sample(tmp_path / str(i) / ("Strike exactpage.wav" if i < PAGE_SIZE else "Strike tail.wav"))
        for i in reversed(range(PAGE_SIZE + 1))
    )
    for text, expected_count in (("absent", 0), ("tail", 1), ("exactpage", PAGE_SIZE), ("strike", PAGE_SIZE + 1)):
        expected = list(window.db.iter_search(text, compact=True))
        statements = []
        window.db.conn.set_trace_callback(statements.append)
        try:
            actual = list(window.db.iter_search(text, compact=True, limit=PAGE_SIZE + 1))
        finally:
            window.db.conn.set_trace_callback(None)
        assert actual == expected and len(actual) == expected_count
        indexed = any("INDEXED BY idx_live_names" in sql for sql in statements)
        assert indexed == (expected_count > PAGE_SIZE)


def test_packed_index_keeps_first_path_and_page_offsets_after_a_duplicate(window, tmp_path):
    from threading import Event

    from soundexplorer_core.storage import normalize_path
    from soundexplorer_services.search import PAGE_SIZE, SearchRequest, run_search

    wait_results(window, 0)
    paths = [str(tmp_path / f"sample_{i:05}.wav") for i in range(3 * PAGE_SIZE)]
    # A legacy spelling in the second fetch refers to the very first hit.
    alias = str(tmp_path / "old" / ".." / "sample_00000.wav")
    window.db.conn.executemany(
        "INSERT INTO files(path,name) VALUES(?,?)",
        [(path, Path(path).name) for path in paths] + [(alias, "sample_00750a.wav")],
    )
    window.db.conn.commit()
    result = run_search(SearchRequest((window.db.path,)), Event(), lambda _: None)
    assert [row["path"] for row in result.rows] == paths
    assert result.positions == {normalize_path(path): i for i, path in enumerate(paths)}
    assert result.rows[2 * PAGE_SIZE + 1]["path"] == paths[2 * PAGE_SIZE + 1]


def test_local_sort_workers_only_after_first_page(window, tmp_path, monkeypatch):
    import sys
    from threading import Event

    from soundexplorer_services import search

    wait_results(window, 0)
    window.db.upsert_many(sample(tmp_path / f"sound_{i}.wav") for i in range(search.PAGE_SIZE + 1))
    original = search.connect
    statements = []

    def tracked(*args, **kwargs):
        db = original(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(search, "connect", tracked)
    request = search.SearchRequest((window.db.path,), text="sound")
    expected = search.run_search(request, Event())
    for remote, cores in ((False, 4), (False, 2), (True, 8)):
        monkeypatch.setattr(search, "is_network_path", lambda path: remote)
        monkeypatch.setattr(search.os, "process_cpu_count", lambda: cores)
        statements.clear()
        result = search.run_search(request, Event(), lambda _: statements.append("published"))
        assert result.rows == expected.rows and result.positions == expected.positions
        assert statements.count("published") == 1
        enabled = not remote and cores >= 4 and sys.maxsize > 2**32
        assert ("PRAGMA threads=2" in statements) == enabled
        if enabled:
            assert statements.index("PRAGMA threads=2") > statements.index("published")


@pytest.mark.parametrize("text", ["", "impact", "metal | wood", '"metal impact"', "impact -wood", "unique"])
def test_first_page_order_matches_full_query(window, tmp_path, text):
    from threading import Event

    from soundexplorer_services.search import SearchRequest, run_search

    wait_results(window, 0)
    names = ["Metal Impact", "metal impact", "Wood Impact", "Metal impact", "Unique"]
    items = [sample(tmp_path / str(i) / f"{names[i % 4]}.wav") for i in reversed(range(1050))]
    items.append(sample(tmp_path / "Unique.wav"))
    window.db.upsert_many(items)
    window.db.conn.execute("UPDATE files SET is_missing=1 WHERE id%17=0")
    window.db.conn.commit()
    request = SearchRequest((window.db.path,), text=text)
    expected_rows = [dict(row) for row in window.db.iter_search(text, compact=True)]
    expected = [row["path"] for row in expected_rows]
    pages = []
    result = run_search(request, Event(), pages.append)
    assert result.rows == expected_rows
    assert len(pages) == int(len(expected) > 500)
    if pages:
        assert [row["path"] for row in pages[0].rows] == expected[:500]


def test_compact_results_keep_text_and_sources_when_a_batch_changes_the_library(window, tmp_path):
    from threading import Event

    from soundexplorer_core.storage import normalize_path
    from soundexplorer_services.search import SearchRequest, run_search

    wait_results(window, 0)
    paths = [tmp_path / f"take_{i:04}.wav" for i in range(505)]
    window.db.upsert_many(dict(sample(p), descr="Steel plate", artist="Foley Team") for p in paths)
    window.db.upsert(dict(sample(paths[-1]), descr="Steel gate", artist="Foley Team"))
    result = run_search(SearchRequest((window.db.path,)), Event(), lambda _: None)
    model = FileTableModel(window.tbl.model().headers)
    model.set_rows(result.rows, positions=result.positions, sources=result.sources)
    assert model.rows[-3]["descr"] is model.rows[-2]["descr"]
    assert model.rows[-1]["descr"] == "Steel gate"
    other = window.dbmgr.create("Other")
    second = tmp_path / "another.wav"
    other.upsert_many([sample(paths[-1]), sample(second)])
    other.conn.close()
    change = run_search(SearchRequest((other.path,)), Event())
    model.merge_batch(change)
    assert model.source_for(str(second)) == model.source_for(str(paths[-1])) == other.path
    assert model.source_for(str(paths[-2])) == window.db.path
    assert model.source_for(str(tmp_path / "not-listed.wav")) is None
    request = SearchRequest((window.db.path, other.path))
    mixed = run_search(request, Event())
    assert len(mixed.rows) == len(paths) + 1
    assert mixed.sources[normalize_path(paths[-1])] == window.db.path
    assert mixed.sources[normalize_path(second)] == other.path
    restored = run_search(SearchRequest((window.db.path,), collection=(str(paths[-1]),)), Event())
    model.merge_batch(restored)
    assert model.source_for(str(paths[-1])) == window.db.path
    assert model._sources == {normalize_path(second): other.path}
    batches = []
    model.thumbnailRequested.connect(batches.append)
    model.thumbnail(model.rows[model.position(str(second))])
    model.thumbnail(model.rows[model.position(str(paths[-1]))])
    until(lambda: batches)
    assert batches == [{other.path: [str(second)], window.db.path: [str(paths[-1])]}]


def test_compact_rows_preserve_scan_edits_sort_and_lazy_retirement(window, tmp_path):
    from threading import Event

    from soundexplorer_services.search import CompactRows, SearchRequest, run_search

    wait_results(window, 0)
    window.db.upsert_many(sample(tmp_path / f"take{i:04}.wav") for i in range(1100))
    request = SearchRequest((window.db.path,))
    result = run_search(request, Event(), lambda _: None)
    records = result.rows
    assert isinstance(records, CompactRows)
    assert isinstance(records._records[-1], tuple)
    tail = records[500:]
    assert isinstance(tail._records[-1], tuple)
    assert tail[-1]["name"] == "take1099.wav"
    assert isinstance(records._records[-1], tuple)
    model = window.tbl.model()
    model.set_rows(records, positions=result.positions, sources=result.sources)
    assert result.sources.positions is result.positions
    assert not model._sources and model.source_for(records[0]["path"]) == window.db.path
    path = str(tmp_path / "take1001.wav")
    added = str(tmp_path / "extra.wav")
    window.db.upsert_many([sample(Path(path), 1.25), sample(Path(added))])
    changes = run_search(SearchRequest((window.db.path,), collection=(path, added)), Event())
    model.merge_batch(changes)
    assert not model._sources
    assert model.rows[model.position(path)]["duration"] == 1.25
    assert model.rows[-1]["path"] == added and model.source_for(added) == window.db.path
    model.sort(COL_FILENAME, Qt.AscendingOrder)
    assert model.position(added) == 0
    window.tbl.remove_result(0)
    assert model.source_for(added) is None and model.source_for(path) == window.db.path
    assert model.position(added) is None and model.rows[model.position(path)]["duration"] == 1.25


def test_paged_results_match_eager_rows_and_keep_edits_local(window, tmp_path):
    from threading import Event

    from soundexplorer_core.storage import RESULT_FIELDS
    from soundexplorer_services.search import PAGE_SIZE, RELEASE_BATCH_SIZE, SearchRequest, run_search

    wait_results(window, 0)
    count = RELEASE_BATCH_SIZE + 17
    window.db.upsert_many(
        dict(sample(tmp_path / f"take_{i:05}.wav", i / 100), descr=f"风声 {i % 5}", ch=1 + i % 6) for i in range(count)
    )
    request = SearchRequest((window.db.path,), descending=True)
    expected = run_search(request, Event())
    published = []
    result = run_search(request, Event(), published.append)
    records = result.rows
    assert published[0].rows == expected.rows[:PAGE_SIZE]
    assert result.positions == expected.positions and records == expected.rows
    assert not records._expanded

    # Keep scalar pages, including the short last one, instead of one container per hit.
    pages = records._records.pages
    assert len(pages) == RELEASE_BATCH_SIZE // PAGE_SIZE
    assert all(len(page) == PAGE_SIZE * len(RESULT_FIELDS) for page in pages[:-1])
    assert len(pages[-1]) == 16 * len(RESULT_FIELDS)
    assert records[1::17] == expected.rows[1::17]
    assert records[::-1] == expected.rows[::-1]
    assert records[RELEASE_BATCH_SIZE - 1 : RELEASE_BATCH_SIZE + 1] == expected.rows[-18:-16]
    with pytest.raises(IndexError):
        _ = records[-len(records) - 1]

    original = records[:]
    changed = dict(records[PAGE_SIZE + 1], duration=100)
    for target in (records, expected.rows):
        target[-17] = changed
        target[RELEASE_BATCH_SIZE - 1] = changed
        del target[RELEASE_BATCH_SIZE:]
        target.append(changed)
        target[PAGE_SIZE + 1] = changed
        target.insert(2 * PAGE_SIZE, changed)
        del target[-3]
        target[5:8] = [changed]
        target.sort(key=lambda row: row["duration"], reverse=True)
    assert records == expected.rows and records[0] is changed
    assert len(original) == count and original[PAGE_SIZE + 1] != changed
    batches = list(records.release_batches(PAGE_SIZE))
    assert all(len(batch) <= PAGE_SIZE for batch in batches)
    assert [batch[0] for batch in batches[-len(pages) :]] == pages
    assert not records._expanded


def test_incremental_analysis_never_walks_the_entire_compact_list(app_module):
    from soundexplorer_services.search_results import CompactRows, SearchResult, SingleLibrarySources

    class GuardedRows(CompactRows):
        def __iter__(self):
            raise AssertionError("Incremental refresh expanded the entire library")

    model = FileTableModel(app_module.MainWindow.COLS)
    data = rows(10000)
    keys = [app_module.normalize_path(row["path"]) for row in data]
    positions = dict(zip(keys, range(len(keys))))
    snapshot = GuardedRows(data)
    sources = SingleLibrarySources(positions, "one.db")
    model.set_rows(snapshot, positions=positions, sources=sources)
    model.complete_page(SearchResult(snapshot, positions, sources))
    updated = dict(data[5], brightness=77)
    extra = dict(path="C:/SFX/new.wav", name="new.wav")
    added = app_module.normalize_path(extra["path"])
    changes = {keys[5]: 0, added: 1}
    model.merge_batch(SearchResult([updated, extra], changes, SingleLibrarySources(changes, "two.db")))
    assert model._by_path is positions and not model._shared_paths
    assert model.rows[5] == updated and model.position(extra["path"]) == 10000
    assert model.source_for(added) == model.source_for(keys[5]) == "two.db"
    assert model.source_for(keys[6]) == "one.db"
    assert not snapshot._expanded


def test_analysis_input_reaches_jobs_on_other_disks_without_pausing_playback(window, monkeypatch):
    from soundexplorer_services import workers

    wait_results(window, 0)
    window.tbl.set_rows(rows(150))
    work = window._work
    first, second = (workers.AnalysisCoordinator(path, gpu=work.gpu_analysis) for path in ("a", "b"))
    with monkeypatch.context() as patch:
        patch.setattr(work, "_active", {"a": first, "b": second})
        window.tbl.verticalScrollBar().setValue(3)
        assert first._interactive_until > 0 and second._interactive_until > 0
        first._interactive_until = second._interactive_until = 0
        window.inp.textEdited.emit("impact")
        assert first._interactive_until > 0 and second._interactive_until > 0
        assert not work.analysis_io_pause.is_set()


def test_large_paged_reset_reuses_order_batches_without_mutating_shared_results(app_module):
    from soundexplorer_services.search import RELEASE_BATCH_SIZE, CompactRows, _PagedRecords

    model = FileTableModel(app_module.MainWindow.COLS)
    data = rows(4 * RELEASE_BATCH_SIZE + 1)
    positions = {app_module.normalize_path(row["path"]): i for i, row in enumerate(data)}
    records = _PagedRecords(data, len(data), [])
    shared = CompactRows(records)
    model.set_rows(shared, positions=positions)
    model.set_rows(data[-2:])
    retired = list(model._retired)
    assert retired[0] is positions
    assert [len(batch) for batch in retired[1:]] == [RELEASE_BATCH_SIZE] * 4 + [1]
    assert all(a is b for a, b in zip(retired[1:], records.order, strict=True))
    assert not shared._expanded
    until(lambda: not model._retired)
    assert not model._release_timer.isActive()
    assert shared == data and len(positions) == len(data)
    assert model.position(data[-1]["path"]) == 1


def test_result_mapping_preserves_legacy_column_lookup():
    import sqlite3
    from contextlib import closing

    from soundexplorer_services.search import _result_cursor

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        cursor = db.execute("SELECT 'hit.wav' AS Path, 'Hit' AS NAME, NULL AS Duration")
        assert _result_cursor(cursor).fetchone() == {"path": "hit.wav", "name": "Hit", "duration": None}
        assert isinstance(db.execute("SELECT 1").fetchone(), sqlite3.Row)


def test_reader_handles_unindexed_legacy_library(tmp_path, app_module):
    import sqlite3

    from soundexplorer_core.storage import LibraryQueries, migrate_library_database

    path = tmp_path / "legacy-reader.db"
    with sqlite3.connect(path) as connection:
        migrate_library_database(connection, path)
        queries = LibraryQueries(connection)
        assert not queries.iter_search("impact", compact=True, limit=501).fetchall()
        assert not queries.iter_search(compact=True, local_snapshot=True).fetchall()
    connection.close()


def test_switch_reuses_initialized_database_and_rejects_stale_folders(window, tmp_path, app_module, monkeypatch):
    wait_results(window, 0)
    original = window._lib_name
    folder = tmp_path / "Other"
    db = window.dbmgr.create("Second")
    window._populate_lib_list()
    db.upsert_many([sample(folder / "a.wav"), sample(folder / "nested" / "b.wav")])
    db.conn.close()
    old = window._folder_token
    checks = MagicMock()
    monkeypatch.setattr(app_module.AudioDatabase, "_deduplicate_paths", checks)
    window._switch_lib("Second")
    until(lambda: window.folderTree.topLevelItemCount() == 2)
    window._folders_ready(old, {"wrong": 55}, ["wrong"])
    assert window.folderTree.topLevelItem(0).text(0) == "All Files (2)"
    assert window.libList.currentItem().text().strip() == "Second  (2)"
    assert window.folderTree.topLevelItem(1).child(0).text(0) == "nested (1)"
    window._switch_lib(original)
    window._switch_lib("Second")
    window._switch_lib(original)
    until(lambda: window.folderTree.topLevelItemCount() == 1)
    assert window.folderTree.topLevelItem(0).text(0) == "All Files (0)"
    checks.assert_not_called()


def test_detached_close_allows_rapid_return_and_does_not_queue_more_connections(window, monkeypatch):
    import sqlite3
    from threading import Event, get_ident

    wait_results(window, 0)
    manager = window.dbmgr
    manager.create("Other").conn.close()
    name, original = window._lib_name, window.db
    started, release = Event(), Event()
    closing_threads = []

    def slow_close(connection):
        closing_threads.append(get_ident())
        started.set()
        release.wait(5)
        connection.close()

    monkeypatch.setattr(manager, "_close_detached", slow_close)
    try:
        assert window._switch_lib("Other")
        assert started.wait(5) and closing_threads[0] != get_ident()
        pending = manager._retiring
        other = window.db
        assert window._switch_lib(name)
        assert window.db is not original and window.db.path == original.path
        assert manager._retiring is pending and not pending[1].done()
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            other.conn.execute("SELECT 1")
    finally:
        release.set()
    pending[1].result(5)
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        original.conn.execute("SELECT 1")
    assert window.db.total_count() == 0


def test_window_close_drains_even_a_queued_library_close(window):
    import sqlite3
    from threading import Event

    from PySide6.QtCore import QTimer

    wait_results(window, 0)
    window.dbmgr.create("Other").conn.close()
    previous = window.db
    release = Event()
    blocker = window.dbmgr._closer.submit(release.wait, 5)
    try:
        assert window._switch_lib("Other")
        pending = window.dbmgr._retiring[1]
        assert not window.close()
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        until(lambda: ticks)
        assert not window._closed and not pending.done()
    finally:
        release.set()
    until(lambda: window._closed)
    assert blocker.result() and pending.result() is None
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        previous.conn.execute("SELECT 1")


def test_pending_sidebar_check_respects_latest_selection_and_tab(window, monkeypatch):
    wait_results(window, 0)
    original = window._lib_name
    window.dbmgr.create("Other").conn.close()
    window._populate_lib_list()
    pending = MagicMock(return_value=True)
    monkeypatch.setattr(window.dbmgr, "path_check_pending", pending)
    window.libList.setCurrentRow(1)
    assert window._library_activation.isActive() and window._lib_name == original
    window.libList.setCurrentRow(0)
    assert not window._library_activation.isActive()
    window.libList.setCurrentRow(1)
    window._add_tab("Another tab", lib_name=original)
    assert not window._library_activation.isActive()
    assert window.libList.currentItem().data(Qt.UserRole) == window._lib_name == original
    window.libList.setCurrentRow(1)
    pending.return_value = False
    until(lambda: window._lib_name == "Other")
    assert not window._library_activation.isActive()
    assert window._settings["last_library"] == "Other"


@pytest.mark.parametrize("action", ["timeout", "scan", "close"])
def test_pending_library_activation_fallback(window, tmp_path, monkeypatch, action):
    wait_results(window, 0)
    initial = window._lib_name
    other = window.dbmgr.create("Other")
    other.conn.close()
    window._populate_lib_list()
    monkeypatch.setattr(window.dbmgr, "path_check_pending", lambda name: True)
    window.libList.setCurrentRow(1)
    assert window._library_activation.isActive()
    if action == "timeout":
        window._activation_deadline = 0
        window._poll_library_selection()
    elif action == "scan":
        monkeypatch.setattr(window._work, "_dispatch", lambda: None)
        window._start_scan([str(tmp_path)])
        assert list(window._work._scan_queue) == [other.path]
    else:
        window.close()
    assert not window._library_activation.isActive()
    assert window._lib_name == (initial if action == "close" else "Other")


def test_ready_library_does_not_launch_empty_analysis_worker(window, monkeypatch):
    from soundexplorer_ui import library_work

    wait_results(window, 0)
    constructor = MagicMock()
    monkeypatch.setattr(library_work, "AnalysisCoordinator", constructor)
    window._start_background_analysis()
    constructor.assert_not_called()


def test_close_pumps_events_until_library_preflight_exits(window, monkeypatch):
    import os
    from threading import Event

    from PySide6.QtCore import QTimer

    from soundexplorer_core import storage

    if os.name != "nt":
        pytest.skip("Only Windows schedules inactive path checks")
    wait_results(window, 0)
    db = window.dbmgr.create("Other")
    db.conn.close()
    window.dbmgr._initialized.discard(db.path)
    entered, release, stopped = Event(), Event(), Event()

    def blocked(uri, cancel):
        entered.set()
        release.wait(3)
        stopped.set()
        return False

    monkeypatch.setattr(storage, "_check_inactive_paths", blocked)
    window.dbmgr.prepare_open("Other")
    check = window.dbmgr._path_checks[db.path]
    ticks = []
    try:
        until(entered.is_set)
        assert not window.close()
        assert not window.close()
        QTimer.singleShot(0, lambda: ticks.append(True))
        until(lambda: ticks)
        assert check.cancelled.is_set() and not stopped.is_set()
        assert not window._closed and not window.dbmgr._path_checks
    finally:
        release.set()
    until(lambda: window._closed)
    assert stopped.is_set() and check.result.done()


@pytest.mark.parametrize("action", ["close", "rescan", "switch", "cancel"])
def test_analysis_shutdown_waits_for_readers_and_preserves_updated_rows(window, tmp_path, monkeypatch, action):
    import time
    from threading import Event

    import soundfile as sf
    from PySide6.QtCore import QTimer

    wait_results(window, 0)
    original = window._lib_name
    if action == "switch":
        window.dbmgr.create("Other").conn.close()
        window._populate_lib_list()
    entered, release, exited = Event(), Event(), Event()
    folder = tmp_path / "empty"
    folder.mkdir()
    paths = [tmp_path / f"old_{i:03}.wav" for i in range(30)]
    window.db.upsert_many(dict(sample(p), analysis_state="pending") for p in paths)
    ticks, scans = [], []

    def blocked(*args, **kwargs):
        entered.set()
        release.wait(4)
        exited.set()
        raise OSError("read interrupted")

    def launch_scan(request):
        assert request.roots == (str(folder),)
        scans.append(exited.is_set())

    monkeypatch.setattr(sf, "SoundFile", blocked)
    monkeypatch.setattr(window._work, "_launch_scanner", launch_scan)
    window._start_background_analysis()
    job = window._analysis_coordinator
    try:
        until(entered.is_set)
        until(lambda: window.db.get_by_path(str(paths[0]))["analysis_state"] == "running")
        # A separate indexer finishes an unclaimed row in the meantime.
        with window.db.conn:
            window.db.conn.execute("UPDATE files SET analysis_state='ready' WHERE path=?", (str(paths[-1]),))
        if action == "close":
            assert not window.close()
        elif action == "switch":
            window._switch_lib("Other")
            assert window._lib_name == "Other" and window.db.total_count() == 0
            # An idle library has no competing work. Returning must attach
            # the cancel button to the live job instead of restarting it.
            assert not job._stop and window.task.isHidden()
            window._switch_lib(original)
            assert window.task.owner is job
            window.task.cancel.click()
            window._switch_lib("Other")
        elif action == "cancel":
            window.task.cancel.click()
        else:
            window._start_scan([str(folder)])
        assert job._stop
        QTimer.singleShot(0, lambda: ticks.append(True))
        until(lambda: ticks)
        deadline = time.monotonic() + 0.375  # longer than the coordinator's wait for a batch
        until(lambda: time.monotonic() >= deadline)
        assert not window._closed and not scans and job.isRunning()
    finally:
        release.set()
        until(lambda: window._analysis_coordinator is not job or not job.isRunning())
    if action == "close":
        until(lambda: window._closed)
    elif action == "rescan":
        until(lambda: bool(scans))
        assert scans == [True]
    elif action == "switch":
        until(lambda: window._analysis_coordinator is None)
        assert window.db.total_count() == 0
        window._switch_lib(original)
        window._work.resume()
        assert window.db.path in window._work._paused_libraries
        assert window._analysis_coordinator is None and not window._work._analysis_queue
    assert exited.is_set()
    with persisted_library(window) as db:
        assert db.get_by_path(str(paths[-1]))["analysis_state"] == "ready"
        assert len(db.pending_analysis()) == len(paths) - 1


def test_returning_to_library_during_read_finishes_it_once(window, tmp_path, monkeypatch):
    from threading import Event

    import numpy as np
    import soundfile as sf

    from soundexplorer_services import workers

    wait_results(window, 0)
    window._resume_timer.stop()
    original = window._lib_name
    window.dbmgr.create("Other").conn.close()
    window._populate_lib_list()
    audio = tmp_path / "take.wav"
    sf.write(audio, np.zeros(4800, dtype=np.float32), 48000)
    window.db.upsert(dict(sample(audio), analysis_state="pending"))
    entered, release = Event(), Event()
    attempts = []
    read = workers.stream_waveform_and_prefix

    def blocked_once(path, *args, **kwargs):
        attempts.append(path)
        if len(attempts) == 1:
            entered.set()
            release.wait(5)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(workers, "stream_waveform_and_prefix", blocked_once)
    # The window fixture disables startup recovery. Simulate an empty scan
    # recovery result each time the current library requests one.
    window._resume_timer.timeout.connect(lambda: window._recovery_ready(window._recovery_token, []))
    window._start_background_analysis()
    first = window._analysis_coordinator
    try:
        until(entered.is_set)
        other = window.dbmgr.open("Other")
        sf.write(tmp_path / "other.wav", np.zeros(4800, dtype=np.float32), 48000)
        other.upsert(dict(sample(tmp_path / "other.wav"), analysis_state="pending"))
        other.conn.close()
        window._switch_lib("Other")
        until(lambda: first.draining)
        window._switch_lib(original)
        until(lambda: not window._resume_timer.isActive())
        assert not first._stop and first.isRunning()
        assert attempts == [str(audio)]
    finally:
        release.set()
    until(lambda: window._analysis_coordinator is None and len(attempts) == 2)
    assert attempts == [str(audio), str(tmp_path / "other.wav")]
    assert window.db.get_by_path(str(audio))["analysis_state"] == "ready"


def test_analysis_claims_only_prioritized_pending_files_and_bounds_cancel_writes(window, tmp_path, monkeypatch):
    from soundexplorer_services import workers

    wait_results(window, 0)
    paths = [tmp_path / f"item_{i}.wav" for i in range(1000)]
    window.db.upsert_many(dict(sample(p), analysis_state="pending") for p in paths)
    probes = MagicMock(return_value=True)
    monkeypatch.setattr(workers, "is_network_path", probes)
    coordinator = workers.AnalysisCoordinator(window.db.path)
    coordinator.prioritize([str(paths[-1]), str(paths[-2])])
    claim = workers.AudioDatabase.claim_analysis
    changes = []
    reads = []

    def competing_claim(db, jobs):
        if not changes:
            with window.db.conn:
                window.db.conn.execute("UPDATE files SET analysis_state='ready' WHERE path=?", (str(paths[-1]),))
            changes.append(db.conn.total_changes)
        return claim(db, jobs)

    def cancel_after_claim(job, preview):
        reads.append((job[0], preview))
        coordinator.cancel()
        raise OSError("cancelled in a reader")

    restore = workers.AudioDatabase.restore_running_analysis

    def count_changes(db, jobs):
        restore(db, jobs)
        changes.append(db.conn.total_changes)

    monkeypatch.setattr(workers.AudioDatabase, "claim_analysis", competing_claim)
    monkeypatch.setattr(workers.AudioDatabase, "restore_running_analysis", count_changes)
    monkeypatch.setattr(coordinator, "_analyze", cancel_after_claim)
    coordinator.run()
    probes.assert_called_once()
    assert reads == [(str(paths[-2]), True)]
    assert changes[1] - changes[0] == 2  # one claim, one restore
    assert not coordinator.provides_preview(str(paths[-2]))
    assert window.db.get_by_path(str(paths[-1]))["analysis_state"] == "ready"
    assert len(window.db.pending_analysis()) == len(paths) - 1


def test_large_result_release_preserves_shared_rows_and_current_page(app_module):
    model = FileTableModel(app_module.MainWindow.COLS)
    data = rows(25001)
    positions = {app_module.normalize_path(row["path"]): i for i, row in enumerate(data)}
    model.set_rows(data, positions=positions)
    model.set_rows(data[-4:])
    assert model._retired
    assert model.rowCount() == 4 and model.position(data[-1]["path"]) == 3
    until(lambda: not model._retired)
    assert not model._release_timer.isActive()
    assert len(data) == len(positions) == 25001
    assert model.index(3, COL_FILENAME).data(Qt.DisplayRole) == data[-1]["name"]


def test_recovery_finds_both_version_directions_and_interrupted_jobs(window, tmp_path):
    from soundexplorer_core.analysis import ANALYSIS_VERSION

    db = window.db
    db.upsert_many(
        dict(sample(tmp_path / f"file_{i}.wav"), analysis_state=state, analysis_version=version)
        for i, (state, version) in enumerate(
            [
                ("ready", ANALYSIS_VERSION - 1),
                ("failed", ANALYSIS_VERSION + 1),
                ("ready", ANALYSIS_VERSION),
                ("running", ANALYSIS_VERSION),
            ]
        )
    )
    assert not db.has_pending_analysis()
    assert db.recover_interrupted_work() == {"analysis": 1, "stale": 2, "scans": 0}
    assert db.has_pending_analysis()
    assert [Path(row["path"]).name for row in db.pending_analysis()] == ["file_0.wav", "file_1.wav", "file_3.wav"]
    assert not any(db.recover_interrupted_work().values())


def test_open_library_refreshes_ucs_without_scan_roots_or_reanalysis(window, tmp_path):
    import struct

    from soundexplorer_core.analysis import ANALYSIS_VERSION, PREVIEW_VERSION
    from soundexplorer_core.storage import METADATA_VERSION

    wait_results(window, 0)
    window._open_ucs()
    browser = window.ucsBrowser
    browser.library_ucs.click()
    until(lambda: browser.counts == {})
    wave = tmp_path / "clip.wav"
    offline = tmp_path / "offline.wav"
    xml = b"<BWFXML><UCS><CATEGORY>WEAPONS</CATEGORY><SUBCATEGORY>ARMOR</SUBCATEGORY><CATID>WEAPArmr</CATID></UCS><USER><LIBRARY>FOLEY</LIBRARY></USER></BWFXML>"
    fmt = struct.pack("<HHIIHH", 1, 1, 48000, 96000, 2, 16)
    body = b"WAVEfmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<Ih", 2, 0)
    body += b"iXML" + struct.pack("<I", len(xml)) + xml + bytes(len(xml) % 2)
    payload = b"RIFF" + struct.pack("<I", len(body)) + body
    wave.write_bytes(payload)
    stamp = wave.stat().st_mtime_ns
    db = window.db
    old = dict(
        sample(wave), metadata_version=2, analysis_version=ANALYSIS_VERSION, analysis_state="ready",
        preview_version=PREVIEW_VERSION, size=len(payload), mtime_ns=stamp, integrated_lufs=-23,
    )
    db.upsert_many([old, dict(old, path=str(offline), name=offline.name, mtime_ns=0, library="Custom")])
    original = dict(db.get_by_path(str(wave)))
    window._work.resume()
    until(lambda: window._scanner is not None and not window._scan_active)
    until(lambda: len(window.tbl.model().rows) == 2 and window.tbl.model().rows[0]["cateid"] == "WEAPArmr")
    until(lambda: browser.items["WEAPONS"].child(0).text(1) == "1")
    assert dict(db.get_by_path(str(wave))) == dict(
        original, category="WEAPONS", subcategory="ARMOR", cateid="WEAPArmr", library="FOLEY",
        metadata_version=METADATA_VERSION,
    )
    assert [r["path"] for r in db.search("WEAPArmr")] == [str(wave)]
    assert wave.read_bytes() == payload and wave.stat().st_mtime_ns == stamp
    assert db.get_by_path(str(offline))["metadata_version"] == 2
    assert [row["path"] for row in db.pending_ucs_batch(0)] == [str(offline)]
    offline.write_bytes(payload)
    window._work.resume()
    until(lambda: not db.has_pending_ucs() and not window._scan_active)
    until(lambda: browser.items["WEAPONS"].child(0).text(1) == "2")
    assert db.get_by_path(str(offline))["library"] == "Custom"
    assert len(db.search("WEAPArmr")) == 2
    assert not db.has_pending_analysis()
    assert not db.conn.execute("SELECT 1 FROM scan_sessions").fetchone()


def test_local_drop_keeps_indexing_past_slow_header_and_resumes(window, tmp_path, monkeypatch):
    from threading import Event

    import numpy as np
    import soundfile as sf
    from PySide6.QtCore import QMimeData, QPointF, QUrl
    from PySide6.QtGui import QDropEvent

    from soundexplorer_services import workers

    wait_results(window, 0)
    folder = tmp_path / "drop"
    folder.mkdir()
    slow = folder / "000.wav"
    sf.write(slow, np.zeros(500), 48000)
    payload = slow.read_bytes()
    for i in range(1, 141):
        (folder / f"{i:03}.wav").write_bytes(payload)
    entered, release = Event(), Event()
    read = workers.read_wave_index

    def slow_read(path, size):
        if path == slow:
            entered.set()
            release.wait(5)
        return read(path, size)

    monkeypatch.setattr(workers, "read_wave_index", slow_read)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(folder))])
    drop = QDropEvent(QPointF(0, 0), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    window.dropEvent(drop)
    try:
        assert drop.isAccepted()
        until(entered.is_set)
        until(lambda: window.db.conn.execute("SELECT COUNT(*) FROM files WHERE rate=48000").fetchone()[0] > 0)
        assert window._scan_active and window.db.get_by_path(str(slow))["rate"] == 0
        window._scanner.cancel()
    finally:
        release.set()
    until(lambda: not window._scan_active and not window._scanner.isRunning())
    assert window.db.conn.execute("SELECT status FROM scan_sessions").fetchone()[0] == "cancelled"
    window._start_scan([str(folder)], recovery=True)
    until(lambda: not window._scan_active and not window._analysis_coordinator)
    ready = window.db.conn.execute(
        "SELECT COUNT(*) FROM files WHERE rate=48000 AND analysis_state='ready' AND waveform_data<>'[]'"
    ).fetchone()[0]
    assert ready == 141


def test_scan_close_stays_responsive_until_directory_read_finishes(window, tmp_path, monkeypatch):
    import os
    import threading

    from PySide6.QtCore import QTimer

    root = tmp_path / "slow share"
    root.mkdir()
    entered = threading.Event()
    release = threading.Event()
    scandir = os.scandir
    checks = []
    stat = os.stat

    def checked_stat(path, *args, **kwargs):
        if path == str(root):
            checks.append(threading.current_thread())
        return stat(path, *args, **kwargs)

    def stalled(path):
        if path == str(root):
            entered.set()
            release.wait(5)
        return scandir(path)

    monkeypatch.setattr(os, "stat", checked_stat)
    monkeypatch.setattr(os, "scandir", stalled)
    window._start_scan([str(root)])
    try:
        until(entered.is_set)
        assert checks and threading.main_thread() not in checks
        assert not window.close()
        assert not window.close()
        tick = []
        QTimer.singleShot(0, lambda: tick.append(True))
        until(lambda: tick)
        assert window._scanner.isRunning() and window._scanner._stop
    finally:
        release.set()
    until(lambda: not window.isVisible() and window._closed)
    assert not window._scanner.isRunning()
    with persisted_library(window) as db:
        assert db.conn.execute("SELECT status FROM scan_sessions").fetchone()[0] == "cancelled"


def test_unavailable_scan_preserves_session_and_existing_entries(window, app_module, tmp_path):
    root = tmp_path / "disconnected"
    path = root / "hit.wav"
    window.db.upsert(sample(path))
    window.db.add_scan_root(str(root))
    window.db.begin_scan_sessions([str(root)], "old")
    window.db.recover_interrupted_work()
    assert window.db.incomplete_scan_candidates() == [app_module.normalize_path(root)]
    assert window.db.incomplete_scan_roots() == []
    window._start_scan([str(root)])
    until(lambda: not window._scan_active)
    assert "Scan path unavailable" in window.feedback.currentMessage()
    assert [row["path"] for row in window.db.search("")] == [str(path)]
    assert tuple(window.db.conn.execute("SELECT scan_id,status FROM scan_sessions").fetchone()) == (
        "old",
        "interrupted",
    )


def test_stale_recovery_cannot_restart_a_manual_scan_or_switch_libraries(window, tmp_path, monkeypatch):
    root = tmp_path / "audio"
    root.mkdir()
    token = window._recovery_token
    window._start_scan([str(root)])
    until(lambda: not window._scan_active)
    old = window._recovery_token
    window.dbmgr.create("Other").conn.close()
    start = MagicMock()
    monkeypatch.setattr(window, "_start_scan", start)
    window._recovery_ready(token, [str(root)])
    window._switch_lib("Other")
    window._recovery_ready(old, [str(root)])
    start.assert_not_called()


def test_finished_waveform_workers_release_their_window(app_module, tmp_path, monkeypatch):
    import gc
    import weakref

    from PySide6.QtCore import QEvent

    window = app_module.MainWindow()
    # As in the window fixture, keep driver warmup out of the synchronous idle-close assertion.
    window._work._cancel_first_paint()
    window.show()
    wait_results(window, 0)
    monkeypatch.setattr(app_module.WaveformWorker, "run", lambda self: None)
    monkeypatch.setattr(app_module.FastWaveformWorker, "run", lambda self: None)
    path = str(tmp_path / "short.wav")
    window._loaded_fp = path
    window._launch_wf_analysis(path, 10, window._wf_request_id, True)
    window._launch_fast_waveform(path, window._fast_wf_request_id)
    refs = [weakref.ref(w) for w in window._wf_workers + window._fast_wf_workers]
    assert len(refs) == 2
    until(lambda: not window._wf_workers and not window._fast_wf_workers)
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    gc.collect()
    assert not any(ref() for ref in refs)
    closed = weakref.ref(window)
    model = weakref.ref(window.tbl.model())
    assert window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(window, QEvent.DeferredDelete)
    window = None
    gc.collect()
    assert closed() is None and model() is None


@pytest.mark.parametrize("origin,action", [("main", "retry"), ("frozen", "change"), ("frozen", "close")])
def test_slow_file_drag_does_not_revive_old_gestures(window, tmp_path, monkeypatch, origin, action):
    from threading import Event, current_thread, main_thread

    from PySide6.QtCore import QTimer

    from soundexplorer_services import file_tasks
    from soundexplorer_ui import results

    until(lambda: not window._search._busy)
    table = window.tbl if origin == "main" else window.tbl.frozen
    old, new = str(tmp_path / "slow.wav"), str(tmp_path / "ok.wav")
    Path(new).touch()
    entered, release = Event(), Event()
    threads, ticks = [], []
    original = file_tasks.os.path.isfile

    def slow_stat(path):
        if path == old:
            threads.append(current_thread())
            entered.set()
            release.wait(5)
            return True
        return original(path)

    monkeypatch.setattr(file_tasks.os.path, "isfile", slow_stat)
    monkeypatch.setattr(results.QApplication, "mouseButtons", lambda: Qt.LeftButton)
    drag = MagicMock()
    drag.return_value.exec.return_value = Qt.CopyAction
    monkeypatch.setattr(results, "QDrag", drag)
    table._check_file_drag([old])
    try:
        until(entered.is_set)
        assert main_thread() not in threads
        if action == "retry":
            table.cancel_file_drag()
            table._check_file_drag([new])
        elif action == "change":
            window.tbl.set_rows(rows(3))
        else:
            assert not window.close()
        QTimer.singleShot(0, lambda: ticks.append(True))
        until(lambda: ticks)
        assert table.drag_check.cancelled
        drag.assert_not_called()
    finally:
        release.set()
    until(lambda: table.drag_check is None)
    if action == "retry":
        drag.return_value.exec.assert_called_once_with(Qt.CopyAction)
        mime = drag.return_value.setMimeData.call_args.args[0]
        assert [Path(url.toLocalFile()) for url in mime.urls()] == [Path(new)]
    else:
        drag.assert_not_called()
    if action == "close":
        until(lambda: window._closed)


@pytest.mark.parametrize("stage", ["preview", "zoom", "player", "cache", "search"])
def test_close_keeps_pumping_events_during_blocked_file_io(window, tmp_path, monkeypatch, stage):
    from threading import Event

    import numpy as np
    import soundfile as sf
    from PySide6.QtCore import QTimer

    from soundexplorer_services import search, waveform_detail

    entered, release = Event(), Event()
    ticks, ready, errors = [], [], []
    path = str(tmp_path / "delayed.wav")
    sf.write(path, np.zeros((4800, 2), np.float32), 48000)
    until(lambda: not window._search._busy)
    window._preview.ready.connect(lambda *_: ready.append("preview"))
    window.wav._reader.ready.connect(lambda *_: ready.append("zoom"))
    window.player.status.connect(errors.append)

    def blocked(*args, **kwargs):
        entered.set()
        release.wait(5)
        raise TimeoutError("offline")

    if stage == "preview":
        monkeypatch.setattr(sf, "info", blocked)
        window._preview.request(path, window.db.path, "", {}, True, 0)
    elif stage == "zoom":
        monkeypatch.setattr(waveform_detail, "window_peaks", blocked)
        window.wav._reader.request(path, None, 17, 200, 10)
    elif stage == "player":
        player = window.player
        monkeypatch.setattr(player, "_ensure_stream", lambda: True)
        player._output_sr, player._output_ch = 48000, 2
        assert player.load(path)
        monkeypatch.setattr(sf, "SoundFile", blocked)
        assert player.play(0)
    elif stage == "search":
        monkeypatch.setattr(search, "run_search", blocked)
        window._refresh()
    else:
        window._wave_store._pool.submit(blocked)
    try:
        until(entered.is_set)
        assert not window.close()
        assert not window.close()
        QTimer.singleShot(0, lambda: ticks.append(True))
        until(lambda: ticks)
        assert window._io_shutdown.isRunning() and not window._closed
        assert not window.player.play(0)
    finally:
        release.set()
    until(lambda: window._closed and not window.isVisible())
    assert not ready and not errors and not window.player._feeder.is_alive()


def test_close_waits_for_region_transfer_without_starting_drag(window, tmp_path, monkeypatch):
    from threading import Event

    import numpy as np

    from soundexplorer_services.file_tasks import RegionTransfer
    from soundexplorer_ui import waveform

    entered = Event()
    release = Event()
    drag = MagicMock()
    monkeypatch.setattr(waveform, "QDrag", drag)

    def blocked_run(self):
        entered.set()
        release.wait(5)

    monkeypatch.setattr(RegionTransfer, "run", blocked_run)
    window.wav.set_transfer_dir(str(tmp_path))
    window.wav.load(np.zeros((4800, 2), dtype=np.float32), 48000, 0.1)
    window.wav._start_real_drag(1, 4799)
    try:
        until(entered.is_set)
        assert not window.close()
        assert window.wav.transfer_job.cancelled
    finally:
        release.set()
    until(lambda: window._closed)
    drag.assert_not_called()
    assert window.wav.transfer_job is None


def test_rejected_region_cleanup_does_not_block_close(window, tmp_path, monkeypatch):
    from threading import Event, current_thread, main_thread

    import numpy as np
    from PySide6.QtCore import QTimer

    from soundexplorer_services import file_tasks
    from soundexplorer_ui import waveform

    entered, release = Event(), Event()
    threads, ticks = [], []
    discard = file_tasks.discard_transfer

    def delayed_discard(*args):
        threads.append(current_thread())
        entered.set()
        release.wait(5)
        discard(*args)

    monkeypatch.setattr(file_tasks, "discard_transfer", delayed_discard)
    monkeypatch.setattr(waveform, "QApplication", MagicMock(mouseButtons=lambda: Qt.LeftButton))
    drag = MagicMock()
    drag.exec.return_value = Qt.IgnoreAction
    monkeypatch.setattr(waveform, "QDrag", lambda owner: drag)
    folder = tmp_path / "regions"
    window.wav.set_transfer_dir(folder)
    window.wav.load(np.zeros((480, 2), dtype=np.float32), 48000, 0.01)
    window.wav._start_real_drag(1, 450)
    try:
        until(entered.is_set)
        assert main_thread() not in threads and len(list(folder.iterdir())) == 1
        assert not window.close()
        QTimer.singleShot(0, lambda: ticks.append(True))
        until(lambda: ticks)
        assert not window._closed
    finally:
        release.set()
    until(lambda: window._closed)
    assert not list(folder.iterdir())


@pytest.mark.parametrize("accepted", [True, False])
def test_region_drag_keeps_file_until_receiver_returns(window, tmp_path, monkeypatch, accepted):
    import numpy as np

    from soundexplorer_ui import waveform

    wav = window.wav
    folder = tmp_path / "regions"
    wav.set_transfer_dir(folder)
    wav.load(np.zeros((480, 2), dtype=np.float32), 48000, 0.01)
    status, seen = [], []
    wav.transferStatus.connect(status.append)
    monkeypatch.setattr(waveform, "QApplication", MagicMock(mouseButtons=lambda: Qt.LeftButton))
    drag = MagicMock()

    def receive(action):
        task = wav.transfer_job
        task.cancel()  # e.g. a release delivered by a nested drag loop
        seen.append((task.output.is_file(), task.isRunning(), task.cancelled))
        if not accepted:
            raise RuntimeError("receiver failed")
        return Qt.CopyAction

    drag.exec.side_effect = receive
    monkeypatch.setattr(waveform, "QDrag", lambda owner: drag)
    wav._start_real_drag(3, 72)
    until(lambda: wav.transfer_job is None)
    assert seen == [(True, True, False)]
    if accepted:
        assert status[-1].startswith("Transferred ") and len(list(folder.iterdir())) == 1
    else:
        assert status[-1] == "Transfer failed · receiver failed" and not list(folder.iterdir())


def test_window_sessions_stop_once_and_release_on_reopen(app_module, monkeypatch):
    import gc
    import weakref

    from PySide6.QtCore import QEvent

    save = MagicMock(wraps=app_module.preferences.save_layout)
    monkeypatch.setattr(app_module.preferences, "save_layout", save)
    for count in range(1, 4):
        win = app_module.MainWindow()
        win.show()
        wait_results(win, 0)
        refs = [weakref.ref(item) for item in (win, win._work, win._results, win._audition, win._lifecycle)]
        win._audition.schedule_fast("late.wav", 1)
        win._audition.schedule_detail(5000, "late.wav", 32, 1, True)
        win._queue_analysis_row_refresh("late.wav")
        win.inp.setText("late")
        win.close()
        until(lambda: win._closed)
        win.close()
        assert save.call_count == count
        assert not any(
            timer.isActive()
            for timer in (
                win._results.debounce,
                win._resume_timer,
                win._work._analysis_refresh_timer,
                win._work._scan_refresh_timer,
                win._audition._fast,
                win._audition._detail,
                win._prefetch_timer,
                win._lifecycle._poll,
            )
        )
        for db in (win.db, win.coldb, win.search_history):
            db.conn.close()
        win.dbmgr._meta.close()
        win.deleteLater()
        QApplication.sendPostedEvents(win, QEvent.DeferredDelete)
        win = None
        gc.collect()
        assert not any(ref() is not None for ref in refs)


def test_switch_keeps_scan_queue_but_discards_analysis_batch_and_old_search(window, tmp_path, monkeypatch):
    wait_results(window, 0)
    first = window._lib_name
    window.dbmgr.create("Other").conn.close()
    changes = MagicMock()
    monkeypatch.setattr(window._search, "refresh_paths", changes)
    monkeypatch.setattr(window._work, "_dispatch", MagicMock())
    window._start_scan([str(tmp_path)])
    window._queue_analysis_row_refresh(str(tmp_path / "old.wav"))
    old = window._search.generation
    assert window._work._scan_queue and window._work._analysis_refresh_timer.isActive()
    window._switch_lib("Other")
    window._switch_lib(first)
    wait_results(window, 0)
    window._refresh_after_analysis()
    changes.assert_not_called()
    assert window._work._scan_queue[window.db.path].roots == (str(tmp_path),)
    assert not window._work._analysis_refresh_timer.isActive()
    window._search.firstPage.emit(old, None)
    window._search.changed.emit(old, None)
    window._search.ready.emit(old, None)
    window._search.failed.emit(old, "late")
    assert window.cnt.text() == "0 files"


def test_cancelled_waveforms_and_old_settings_cannot_replace_analysis(window, app_module, tmp_path, monkeypatch):
    wait_results(window, 0)
    path = str(tmp_path / "preview.wav")
    saved = MagicMock()
    monkeypatch.setattr(window, "_save_analysis_cache", saved)
    worker = app_module.WaveformWorker(path, 20, dict(window._settings), True)
    window._wf_workers.append(worker)
    worker.colorsReady.connect(window._on_wf_colors)
    worker.regionsReady.connect(window._on_wf_regions)
    source = (1024, 100)
    worker.colorsReady.emit(path, [1], source)
    assert window._analysis_cache[path]["colors"] == [1]
    worker._settings["region_min_gap_ms"] = 9876
    worker.regionsReady.emit(path, [2], source)
    assert "regions" not in window._analysis_cache[path]
    worker._settings = dict(window._settings)
    window._audition.cancel_waveforms()
    worker.colorsReady.emit(path, [3], source)
    assert saved.call_count == 1 and window._analysis_cache[path]["colors"] == [1]
    window._wf_workers.remove(worker)


def test_preview_queue_drops_superseded_requests_before_reading(app_module, monkeypatch):
    from threading import Event

    from soundexplorer_services.preview import PreviewController

    controller = PreviewController(None, None, None)
    gate = Event()
    entered = []
    delivered = []

    def prepare(token, cancel, path, *_):
        entered.append(path)
        gate.wait(4)
        if not cancel.is_set():
            controller._post_ready(token, path)

    monkeypatch.setattr(controller, "_prepare", prepare)
    controller.ready.connect(lambda _, value: delivered.append(value))
    try:
        for i in range(2):
            controller.request(str(i), "", "", {}, False, 0)
            until(lambda: len(entered) == i + 1)
        for i in range(2, 42):
            controller.request(str(i), "", "", {}, False, 0)
        gate.set()
        until(lambda: delivered)
        assert entered == ["0", "1", "41"]
        assert delivered == ["41"]
    finally:
        gate.set()
        controller.close()


def test_thumbnail_backpressure_keeps_visible_paths_and_rejects_stale_updates(app_module):
    model = FileTableModel(app_module.MainWindow.COLS)
    data = rows(450)
    paths = [row["path"] for row in data]
    keys = [app_module.normalize_path(path) for path in paths]
    model.set_rows(data, sources=dict.fromkeys(keys, "sfx.db"))
    batches = []
    model.thumbnailRequested.connect(batches.append)
    model.thumbnail(data[0])
    until(lambda: batches)
    for i in range(1, 450):
        model.thumbnail(data[i])
        model.retain_pending(max(1, i - 2), i)
    assert not model._batch_timer.isActive() and len(batches) == 1
    model.update_path(paths[0], dict(data[0], waveform_data="[[0.6,-0.2]]"))
    model.accept_thumbnails({keys[0]: [[1, -1]]})
    assert model.thumbnail(model.rows[0]) == [[0.6, -0.2]]
    until(lambda: len(batches) == 2)
    assert batches[1] == {"sfx.db": paths[-3:]}
    model.cancel_thumbnails()
    model.accept_thumbnails({keys[-1]: [[1, -1]]})
    assert model.thumbnail(data[-1]) == []
    until(lambda: len(batches) == 3)
    assert batches[2] == {"sfx.db": [paths[-1]]}
    model.accept_thumbnails({keys[2]: [[0.7, -0.7]]})
    model.accept_thumbnails({keys[-1]: [[0.4, -0.9]]})
    assert model.thumbnail(data[-1]) == [[0.4, -0.9]]


def test_large_compact_rows_bound_expansion_and_keep_edits_across_pages(window, tmp_path, monkeypatch):
    from threading import Event

    from soundexplorer_services.search import PAGE_SIZE, SearchRequest, run_search
    from soundexplorer_ui.results import TableSelection

    wait_results(window, 0)
    count = 7 * PAGE_SIZE
    paths = [str(tmp_path / f"sfx_{i:05}.wav") for i in range(count)]
    window.db.upsert_many(dict(sample(Path(p)), descr=f"音效 {i % 3}") for i, p in enumerate(paths))
    result = run_search(SearchRequest((window.db.path,)), Event(), lambda _: None)
    records = result.rows
    assert records[601]["descr"] is records[604]["descr"]
    assert records[-1] is records[count - 1]
    for i in range(count):
        assert records[i]["path"] == paths[i]
    assert len(records._expanded) <= 2 * PAGE_SIZE
    assert isinstance(records._records[601], tuple)
    assert records[601]["path"] == paths[601]
    monkeypatch.setattr(window, "_request_preview", MagicMock())
    selected = (paths[22], paths[1700], paths[-1])
    window.tbl.set_rows(
        records, TableSelection(selected, paths[-1]), positions=result.positions, sources=result.sources
    )
    model = window.tbl.model()
    assert set(window.tbl.get_selected_paths()) == set(selected)
    assert model.update_path(paths[-1], dict(records[-1], duration=3.0))
    assert records[-1]["duration"] == 3.0
    for i in range(1600):
        records[i]
    model.sort(COL_FILENAME, Qt.DescendingOrder)
    assert records[0]["duration"] == 3.0 and model.position(paths[-1]) == 0
    assert set(window.tbl.get_selected_paths()) == set(selected)
    assert isinstance(records._records[601], tuple)
    window.tbl.remove_result(1)
    assert model.position(paths[-2]) is None and records[1]["path"] == paths[-3]


def test_switch_away_and_back_does_not_publish_a_cancelled_scan(window, tmp_path, app_module, monkeypatch):
    from threading import Event

    wait_results(window, 0)
    window.dbmgr.create("Other").conn.close()
    name = window._lib_name
    entered, release = Event(), Event()
    path = str(tmp_path / "stale.wav")

    def blocked(scanner):
        entered.set()
        release.wait(4)
        scanner.batchReady.emit([path])
        scanner.detailReady.emit(path, [[0.7, -0.4]])
        scanner.done.emit({"db_path": scanner.db.path, "completed": False})

    monkeypatch.setattr(app_module.Scanner, "run", blocked)
    refresh = MagicMock()
    monkeypatch.setattr(window._search, "refresh_paths", refresh)
    window._start_scan([str(tmp_path)])
    try:
        until(entered.is_set)
        window._switch_lib("Other")
        assert not window._scanner._stop and window.task.isHidden()
        window._switch_lib(name)
        assert window.task.owner is window._scanner
        window.task.cancel.click()
        until(lambda: not window._resume_timer.isActive() and not window._search._busy)
        assert window._scanner._stop and window._scan_active
    finally:
        release.set()
        until(lambda: not window._scanner.isRunning() and not window._scan_active)
    assert window.task.owner is None
    assert path not in window._analysis_cache and not window._work._scan_paths
    refresh.assert_not_called()


def test_thumbnail_read_does_not_wait_for_search_and_directory_workers(window, tmp_path):
    from threading import Event

    wait_results(window, 0)
    path = str(tmp_path / "first.wav")
    window.db.upsert(sample(Path(path)))
    release = Event()
    workers = [window._search._pool.submit(release.wait, 8) for _ in range(2)]
    replies = []
    window._search.thumbnails.connect(lambda generation, images: replies.append(images))
    try:
        window._search.request_thumbnails({window.db.path: [path]})
        until(lambda: bool(replies))
        assert len(next(iter(replies[0].values()))) == 2
        assert all(not worker.done() for worker in workers)
    finally:
        release.set()


def test_slow_thumbnail_read_does_not_starve_search(window, tmp_path, monkeypatch):
    from threading import Event

    wait_results(window, 0)
    entered, release = Event(), Event()
    calls = []
    window.db.upsert_many([sample(tmp_path / "first.wav"), sample(tmp_path / "second.wav")])
    model = window.tbl.model()
    original = window._search._load_thumbnails

    def slow(generation, batch, cancel):
        calls.append(generation)
        entered.set()
        release.wait(4)
        original(generation, batch, cancel)

    monkeypatch.setattr(window._search, "_load_thumbnails", slow)
    window._refresh()
    wait_results(window, 2)
    try:
        model.thumbnail(model.rows[0])
        until(entered.is_set)
        for _ in range(20):
            model.thumbnail(model.rows[1])
            model._request_batch()
        assert len(calls) == 1
        window.inp.setText("second")
        window._refresh()
        wait_results(window, 1)
        assert model.rows[0]["name"] == "second.wav"
    finally:
        release.set()
    until(lambda: model.thumbnail(model.rows[0]))
    assert model.thumbnail(model.rows[0]) == [[0.2, -0.1], [0.5, -0.7]]
    assert len(calls) == 2 and calls[0] != calls[1]


def test_prefix_typing_and_advanced_filters(window, tmp_path):
    from dataclasses import asdict

    from soundexplorer_core.storage import AudioFilters
    from soundexplorer_ui.results import COL_KEYWORDS
    from soundexplorer_ui.search_controls import FilterDialog

    wait_results(window, 0)
    a = tmp_path / "WEAPArmr_BodyArmor Movement_ST.wav"
    b = tmp_path / "WEAPArmr_BodyArmor Hit.wav"
    window.db.upsert_many(
        [
            dict(
                sample(a),
                ch=2,
                cat="WEAPONS",
                subcat="ARMOR",
                cateid="WEAPArmr",
                library="FOLEY",
                descr="metal impact",
                metadata_json=json.dumps({"Keywords": "steel, close"}),
            ),
            dict(sample(b, 3), descr="heavy glass impact"),
        ]
    )
    for text in ("bodyarmor", "bodyarmo", "bodyarmor m", "bodyarmor mo"):
        window.inp.setText(text)
        until(lambda: window._results._scope[3] == text and window.cnt.text().endswith((" file", " files")))
        assert window.tbl.rowCount() == (1 if " " in text else 2)
        assert window.tbl.match_pattern.findall(a.name) == (
            ["BodyArmor", text.split()[1].title()] if " " in text else [text.title().replace("Bodya", "BodyA")]
        )
    assert window.tbl.model().index(0, COL_KEYWORDS).data() == "steel, close"

    def search(text, **kwargs):
        return [row["path"] for row in window.db.iter_search(text, interactive=True, filters=AudioFilters(**kwargs))]

    assert not search("bodyarmo", match="exact")
    assert not search('"bodyarmo"')
    assert search("bodyamror", match="fuzzy") == [str(b), str(a)]
    assert search("glass steel", any_term=True, exclude="glass") == [str(a)]
    assert search("metal | glass -heavy") == [str(a)]
    assert search("metal OR glass NOT heavy") == [str(a)]
    assert search("metal AND close") == [str(a)]
    assert search("2 秒以内的立体声金属撞击，不要玻璃", natural=True) == [str(a)]
    assert search("stereo metal under 2s", natural=True) == [str(a)]
    assert search("金属", translate=True) == [str(a)]
    assert search(
        "",
        keywords="steel,close",
        library="foley",
        fmt="wav",
        cateid="WEAPArmr",
        subcategory="armor",
        rms=(-30, -12),
        brightness=(5, 25),
    ) == [str(a)]
    assert not search("steel", noisiness=(0, 40))
    d = FilterDialog(AudioFilters(), window)
    d.token = 41
    window._search.facets.connect(d.load_facets)
    window._search.request_categories(window._databases(), d.token)
    until(lambda: d.facets["cateid"].findText("WEAPArmr") >= 0)
    d.facets["cateid"].setEditText("WEAPArmr")
    d.link_subcategory()
    assert d.category.currentText() == "WEAPONS" and d.facets["subcategory"].currentText() == "ARMOR"
    d.link_category()
    d.facets["subcategory"].setEditText("ARMOR")
    d.link_id()
    assert d.facets["cateid"].currentText() == "WEAPArmr"
    d.natural.setChecked(True)
    d.query.setText("立体声金属撞击")
    d.keywords.setText("steel")
    d.ranges["brightness"][1].setValue(42)
    expected = d.values()
    assert AudioFilters.restore(json.loads(json.dumps(asdict(expected)))) == expected
    d.accept()
    recent = FilterDialog(AudioFilters(), window)
    recent.load_snapshot(recent.history.itemData(1))
    assert recent.query.text() == "立体声金属撞击" and recent.values() == expected
    recent.reset()
    assert recent.values() == AudioFilters()


def test_switch_retains_display_and_thumbnail_seek(window, monkeypatch, tmp_path):
    import numpy as np
    import soundfile as sf

    from soundexplorer_ui.results import COL_WAVEFORM

    wait_results(window, 0)
    window._settings["auto_play"] = False
    paths = [tmp_path / "a.wav", tmp_path / "b.wav"]
    for path in paths:
        sf.write(path, np.zeros((4800, 2)), 48000)
        window.db.upsert(sample(path))
    monkeypatch.setattr(window, "_start_fast_waveform", lambda fp: None)
    monkeypatch.setattr(window, "_start_wf_analysis", lambda fp: None)
    monkeypatch.setattr(window.player, "_ensure_stream", lambda: True)
    window.player._output_ch, window.player._output_sr = 2, 48000
    window._refresh()
    wait_results(window, 2)
    window.tbl.setCurrentCell(0, 1)
    until(lambda: window.infoPanel.path == str(paths[0]))
    window.eq.restore_processing({"bands": [{"hz": 80}, {"hz": 350}], "channel": 2})
    window.eq.select(1)
    window.eq.gain.setValue(4)
    window.eq.lock.setChecked(True)
    window.tbl.setCurrentCell(1, 1)
    assert window.infoPanel.path == str(paths[0]) and window.wav.timeline.frames == 4800
    assert not window.player.ok and not window.wav.isEnabled()
    rect = window.tbl.visualRect(window.tbl.model().index(1, COL_WAVEFORM))
    QTest.mouseClick(window.tbl.viewport(), Qt.LeftButton, pos=rect.center())
    until(lambda: window.player.playing)
    assert abs(window.player.current_frame - 2400) < 80
    assert window.tbl.playing_path == str(paths[1]) and 0.45 < window.tbl.progress < 0.55
    assert window.eq.gain.value() == 4 and window.player.processing.channel == 0
    window._stop()
    assert str(paths[1]) in window.tbl.played_paths
    window.eq.lock.setChecked(False)
    window.tbl.setCurrentCell(0, 1)
    until(lambda: window.infoPanel.path == str(paths[0]))
    assert window.eq.gain.value() == 0


def test_eq_dynamic_bands_cutoffs_and_channel_bypass(window):
    window.resize(1440, 900)
    eq = window.eq
    eq.load("one", 48000, 2)
    QApplication.processEvents()
    assert [band.mode for band in eq.bands] == ["Low Cut", "Bell", "Bell", "High Cut"]
    assert not window.player.processing.active(2)
    eq.select(0)
    eq.hz.setValue(100)
    assert window.player.processing.active(2) and not eq.gain.isEnabled()
    rect = eq.graph.plot()
    pos = (rect.topLeft() + rect.center()).toPoint() / 2
    QTest.mouseDClick(eq.graph, Qt.LeftButton, pos=pos)
    assert len(eq.bands) == 5 and eq.index == 4 and eq.bands[4].gain > 0
    eq.mode.setCurrentText("Tilt")
    eq.monitor.setCurrentText("Side")
    assert window.player.options.route == "Side"
    assert window.wav.processing == window.player.processing and window.wav.processing.bands[4].mode == "Tilt"
    eq.enabled.setChecked(False)
    assert not window.wav.processing.bands and window.wav.processing.channel == 0
    eq.lock.setChecked(True)
    eq.load("two", 96000, 2)
    assert eq.index == 4 and eq.mode.currentText() == "Tilt"
    eq.lock.setChecked(False)
    eq.load("three", 44100, 2)
    assert len(eq.bands) == 4 and eq.index < 4


@pytest.mark.parametrize("mode", [0, 1, 2, 3])
def test_equalizer_matches_player_and_daw_transfers(window, tmp_path, monkeypatch, mode):
    from dataclasses import asdict

    import numpy as np
    import soundfile as sf

    from soundexplorer_services.file_tasks import FileDragCheck, RegionTransfer

    window.resize(1440, 900)
    wait_results(window, 0)
    source = tmp_path / "stereo.wav"
    t = np.arange(48000) / 48000
    samples = np.column_stack((0.2 * np.sin(2 * np.pi * 1600 * t), 0.1 * np.sin(2 * np.pi * 800 * t))).astype(
        np.float32
    )
    sf.write(source, samples, 48000, subtype="FLOAT")
    original = source.read_bytes()
    player = window.player
    monkeypatch.setattr(player, "_ensure_stream", lambda: True)
    player._output_ch, player._output_sr = 2, 48000
    assert player.load(str(source), cached_data=(samples, 48000))
    eq = window.eq
    eq.load(str(source), 48000, 2)
    eq.select(2)
    eq.gain.setValue(6)
    eq.restore_processing({"bands": [asdict(band) for band in eq.bands], "channel": mode})
    settings = window.wav.processing
    player.vol = 1
    assert player.play(0)
    out = np.empty((4096, 2), np.float32)
    for pos in range(0, 4096, 512):
        until(lambda: player._ring_frames >= 512)
        player._callback(out[pos : pos + 512], 512, None, None)
    eq.meter()
    assert len(eq.graph.peaks) == (1 if mode else 2)
    player.stop()
    task = RegionTransfer(
        source, source.name, None, 48000, tmp_path / "regions", 0, len(out), frames=len(samples), processing=settings
    )
    task.run()
    assert task.output and sf.info(task.output).subtype == "FLOAT", task.error
    exported = sf.read(task.output, dtype="float32", always_2d=True)[0]
    assert exported.shape == (4096, 1 if mode else 2)
    np.testing.assert_allclose(out, np.repeat(exported, 2, axis=1) if mode else exported, atol=1e-6)
    if mode in (0, 1):
        assert np.max(out[1000:, 0]) == pytest.approx(0.2 * 10 ** (0.3), abs=0.005)
    if mode == 2:
        assert np.max(out[1000:, 0]) < 0.16
    whole = FileDragCheck([str(source)], settings, tmp_path / "whole")
    whole.run()
    assert len(whole.paths) == 1 and whole.paths[0] != str(source)
    full = sf.read(whole.paths[0], dtype="float32", always_2d=True)[0]
    np.testing.assert_array_equal(full[: len(out)], exported)
    whole.discard()
    assert not Path(whole.paths[0]).exists()
    assert source.read_bytes() == original


def test_existing_ucs_keyword_upgrade_and_adjacent_cover(window, tmp_path):
    import struct

    import numpy as np
    import soundfile as sf
    from PySide6.QtGui import QImage

    from soundexplorer_core.storage import METADATA_VERSION
    from soundexplorer_services.preview import read_artwork
    from soundexplorer_services.workers import Scanner

    directory = tmp_path / "armor"
    directory.mkdir()
    cover = tmp_path / "cover.png"
    image = QImage(64, 64, QImage.Format_RGB32)
    image.fill(Qt.blue)
    assert image.save(str(cover))
    wave = directory / "sample.wav"
    sf.write(wave, np.zeros((150, 2)), 48000)
    xml = b"<BWFXML><USER><KEYWORDS>metal clink, leather creak</KEYWORDS></USER></BWFXML>"
    payload = wave.read_bytes() + b"iXML" + struct.pack("<I", len(xml)) + xml + bytes(len(xml) % 2)
    original = payload[:4] + struct.pack("<I", len(payload) - 8) + payload[8:]
    wave.write_bytes(original)
    assert read_artwork(str(wave)) == cover.read_bytes()
    stamp = wave.stat().st_mtime_ns
    db = window.db
    db.upsert(
        dict(
            sample(wave),
            metadata_version=3,
            cat="WEAPONS",
            subcat="ARMOR",
            cateid="WEAPArmr",
            library="My library",
            metadata_json='{"custom":"keep"}',
            size=len(original),
            mtime_ns=stamp,
        )
    )
    before = dict(db.get_by_path(str(wave)))
    scan = Scanner([], db, recovery=True)
    assert scan._refresh_ucs(db) == (1, 0)
    after = dict(db.get_by_path(str(wave)))
    raw = json.loads(after["metadata_json"])
    assert raw == {"custom": "keep", "Keywords": "metal clink, leather creak"}
    assert after == dict(before, metadata_version=METADATA_VERSION, metadata_json=after["metadata_json"])
    assert len(db.search("creak")) == 1
    assert scan._refresh_ucs(db) == (0, 0)
    assert wave.read_bytes() == original and wave.stat().st_mtime_ns == stamp


@pytest.mark.parametrize("volume", [0, 37])
def test_session_restores_layout_monitor_and_sort_independent_of_slots(window, app_module, volume):
    from soundexplorer_ui.results import COL_DURATION, COL_RATE

    window.resize(1350, 800)
    snapshot = window._gather_layout()
    assert app_module.save_layout_slot(0, snapshot)
    window.bSidebar.setChecked(False)
    window.bToggleInfo.setChecked(False)
    header = window.tbl.horizontalHeader()
    header.moveSection(header.visualIndex(COL_RATE), 0)
    window.tbl.setColumnHidden(COL_RATE, False)
    header.resizeSection(COL_RATE, 173)
    window.tbl.setColumnHidden(COL_DURATION, True)
    header.setSortIndicator(COL_RATE, Qt.DescendingOrder)
    window.volSld.setValue(volume)
    window.bMatch.click()
    window.close()
    until(lambda: window._closed)
    reopened = app_module.MainWindow()
    reopened.show()
    try:
        QApplication.processEvents()
        assert app_module.load_layout_slot(0) == snapshot
        assert reopened.sidebar.isHidden() and not reopened.bSidebar.isChecked()
        assert reopened.infoPanel.isHidden() and not reopened.bToggleInfo.isChecked()
        assert reopened.tbl.isColumnHidden(COL_DURATION) and not reopened.tbl.isColumnHidden(COL_RATE)
        header = reopened.tbl.horizontalHeader()
        assert header.logicalIndex(0) == COL_RATE and header.sectionSize(COL_RATE) == 173
        assert reopened._sort_order == (COL_RATE, Qt.DescendingOrder)
        assert reopened.volSld.value() == volume and reopened.player.vol == pytest.approx(volume / 100)
        assert reopened.bMatch.isChecked() and reopened.player.options.match
        reopened._quick_load_layout(0)
        assert not reopened.sidebar.isHidden() and reopened.bSidebar.isChecked()
        assert reopened.bMatch.isChecked() and reopened.volSld.value() == volume
    finally:
        reopened.close()
        until(lambda: reopened._closed)


def test_highlighted_results_keep_visible_words_when_resizing(window):
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtWidgets import QStyleOptionViewItem

    from soundexplorer_ui.results import COL_DESCRIPTION

    wait_results(window, 0)
    window._settings.update(theme="signal", auto_play=False)
    window._apply_theme()
    table = window.tbl
    prefix = "GORE - WEAP - Hammer_Small_Whoosh"
    name = prefix + "_Impact_NoGore_1.wav"
    table.set_rows([dict(rows(1)[0], name=name, descr=name)])
    table.set_highlight("weap whoosh hammer", window._filters)
    option = QStyleOptionViewItem()
    option.font = table.font()
    prefix_width = table.fontMetrics().horizontalAdvance(prefix)

    def render(view, column, width):
        option.rect = QRect(0, 0, width, 30)
        image = QImage(option.rect.size(), QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        with QPainter(image) as painter:
            view.itemDelegate().paint(painter, option, table.model().index(0, column))
        return image.copy(0, 0, prefix_width, image.height())

    for view, column in ((table, COL_FILENAME), (table.frozen, COL_FILENAME), (table, COL_DESCRIPTION)):
        full = render(view, column, table.fontMetrics().horizontalAdvance(name) + 60)
        for width in range(prefix_width + 40, prefix_width + 100):
            assert render(view, column, width) == full, (column, width)


def test_filename_highlights_stay_visible_during_header_drag(window):
    from PySide6.QtCore import QPoint

    wait_results(window, 0)
    window.resize(1500, 900)
    window._settings.update(theme="signal", auto_play=False)
    window._apply_theme()
    table = window.tbl
    name = "GORE - WEAP - Hammer_Small_Whoosh_Impact_NoGore_1.wav"
    table.set_rows([dict(rows(1)[0], name=name)])
    table.set_highlight("weap whoosh hammer", window._filters)
    table.setColumnWidth(COL_FILENAME, 340)
    QApplication.processEvents()
    header = table.horizontalHeader()
    left = header.sectionViewportPosition(COL_FILENAME)
    origin = table.viewport().mapTo(window, QPoint(left, table.rowViewportPosition(0)))

    def prefix():
        frame = window.screen().grabWindow(int(window.winId()), origin.x(), origin.y(), 145, table.rowHeight(0))
        assert not frame.isNull()
        return frame.toImage()

    wide = prefix()
    handle = QPoint(left + header.sectionSize(COL_FILENAME) - 1, header.height() // 2)
    QTest.mousePress(header.viewport(), Qt.LeftButton, pos=handle)
    changes = []
    try:
        for width in [*range(165, 341), *range(339, 164, -1)]:
            handle.setX(left + width - 1)
            QTest.mouseMove(header.viewport(), handle, delay=0)
            QApplication.processEvents()
            assert table.columnWidth(COL_FILENAME) == width
            current = prefix()
            if not changes or changes[-1] != current:
                changes.append(current)
    finally:
        QTest.mouseRelease(header.viewport(), Qt.LeftButton, pos=handle)
    narrow = changes[0]
    assert narrow != wide
    assert changes == [narrow, wide, narrow]


def test_search_highlight_options_apply_to_existing_results(window, app_module, monkeypatch):
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QBrush

    from soundexplorer_ui import delegates

    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    window.tbl.set_highlight("weapons imp", window._filters)
    pattern = window.tbl.match_pattern
    delegate = window.tbl.itemDelegate()
    layout = MagicMock()
    layout.FormatRange = delegates.QTextLayout.FormatRange
    monkeypatch.setattr(delegates, "QTextLayout", layout)

    def choose(dialog):
        dialog.highlightMatches.setChecked(enabled)
        assert dialog.highlightText.isEnabled() == dialog.highlightBackground.isEnabled() == enabled
        dialog.highlightText.setChecked(text)
        dialog.highlightBackground.setChecked(background)
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(app_module.SettingsDialog, "exec", choose)
    for enabled, text, background in [(True, True, False), (True, False, True), (False, True, True),
                                      (True, False, False), (True, True, True)]:
        window._open_settings(page="Appearance")
        assert window.tbl.match_pattern == pattern
        settings = app_module.load_config()
        assert settings["highlight_matches"] == enabled
        assert settings["highlight_text"] == text and settings["highlight_background"] == background
        drawn = delegate._matched_label(MagicMock(), QRect(0, 0, 300, 25), "WEAPONS_SWORD_IMPACT", window.font())
        assert drawn == (enabled and (text or background))
        if drawn:
            spans = layout.return_value.setFormats.call_args.args[0]
            assert len(spans) == 2
            assert (spans[0].format.foreground() != QBrush()) == text
            assert (spans[0].format.background() != QBrush()) == background


def test_startup_update_capsule_is_shared_and_never_downloads(window, monkeypatch):
    from soundexplorer_services import updates
    from soundexplorer_ui.update_check import UpdateCheck

    session = window.updateCapsule.session
    monkeypatch.setattr(session, "started", False)
    monkeypatch.setattr(session, "offer", None)
    monkeypatch.setattr(session, "message", "")
    release = updates.Release("3.99.0", "test.exe", 1024, "0"*64, ("Test",))
    check = MagicMock(return_value=(release, ("COS",)))
    download = MagicMock()
    monkeypatch.setattr(updates, "check", check)
    monkeypatch.setattr(updates, "save_update", download)
    window._settings["auto_check_updates"] = False
    window._check_updates_on_startup()
    check.assert_not_called()
    window._settings["auto_check_updates"] = True
    window._check_updates_on_startup()
    until(lambda: not session.busy)
    window._check_updates_on_startup()
    check.assert_called_once()
    assert not window.updateCapsule.isHidden()
    assert "3.99.0" in window.updateCapsule.toolTip()
    settings = MagicMock()
    monkeypatch.setattr(window, "_open_settings", settings)
    window.updateCapsule.click()
    settings.assert_not_called()
    assert session.dialog.release == release and session.dialog.isVisible()
    assert not window.updateCapsule.gap.isHidden()
    session.dialog.later.click()
    assert session.dialog is None and session.offer[0] == release
    page = UpdateCheck()
    assert page.session is session and "3.99.0" in page.details.text()
    download.assert_not_called()
    session._finish("No update", None)
    assert window.updateCapsule.isHidden()
    assert window.updateCapsule.gap.isHidden()
    page.close()


@pytest.fixture
def update_offer(window, monkeypatch, tmp_path):
    from soundexplorer_services import update_install as installer
    from soundexplorer_services import updates

    session = window.updateCapsule.session
    item = updates.Release("3.99.9", "test.exe", 120000, "0" * 64, ("## Fixes", "<i>New</i>", "音效分析"))
    monkeypatch.setattr(session, "offer", (item, ("COS",)))
    monkeypatch.setattr(session, "message", "3.99.9")
    monkeypatch.setattr(installer, "check_host", MagicMock())
    monkeypatch.setattr(installer, "update_root", lambda: tmp_path)
    monkeypatch.setattr(updates, "prepare_installer", MagicMock())
    monkeypatch.setattr(installer, "stage_helper", MagicMock())
    session.changed.emit()
    yield session, installer, updates
    if session.dialog is not None:
        session.dialog.reject()
        until(lambda: session.dialog is None)


def test_update_notes_dismiss_and_reopen(window, update_offer):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QLabel

    session, installer, updates = update_offer
    QApplication.processEvents()
    assert window.bToggleInfo.x() - window.updateCapsule.geometry().right() >= 16
    for dismiss in ("escape", "outside", "later"):
        window.updateCapsule.click()
        dlg = session.dialog
        window.updateCapsule.click()
        assert session.dialog is dlg
        labels = dlg.notes.findChildren(QLabel)
        assert any(item.text() == "<i>New</i>" and item.textFormat() == Qt.PlainText for item in labels)
        if dismiss == "escape":
            QTest.keyClick(dlg, Qt.Key_Escape)
        elif dismiss == "outside":
            QTest.mouseClick(dlg.childAt(QPoint(5, 5)), Qt.LeftButton, pos=QPoint(5, 5))
        else:
            dlg.later.click()
        assert session.dialog is None
    updates.prepare_installer.assert_not_called()
    installer.stage_helper.assert_not_called()


def test_update_download_progress_cancel_then_retry(window, update_offer):
    import threading

    session, installer, updates = update_offer
    entered = threading.Event()

    def read(release, sources, root, downloads, progress, cancelled):
        progress("Downloading…", 60000)
        entered.set()
        for _ in range(200):
            if cancelled():
                raise updates.Cancelled
            QTest.qSleep(5)

    updates.prepare_installer.side_effect = read
    window.updateCapsule.click()
    dlg = session.dialog
    dlg.confirm.click()
    dlg.confirm.click()
    until(lambda: entered.is_set() and dlg.progress.bar.value() == 60000)
    assert "50%" in dlg.progress.amount.text()
    dlg.later.click()
    until(lambda: session.dialog is None)
    assert updates.prepare_installer.call_count == 1
    installer.stage_helper.assert_not_called()
    updates.prepare_installer.side_effect = updates.UpdateError("Invalid signature")
    window.updateCapsule.click()
    session.dialog.confirm.click()
    until(lambda: session.dialog.error.isVisible())
    assert "signature" in session.dialog.error.text() and session.offer
    installer.stage_helper.assert_not_called()


def test_update_interrupts_work_uses_one_confirmation(window, update_offer, monkeypatch):
    session, installer, updates = update_offer
    handoff = installer.stage_helper.return_value
    handoff.process.poll.return_value = None
    monkeypatch.setattr(window._work, "scan_active", True)
    window.updateCapsule.click()
    session.dialog.confirm.click()
    until(lambda: installer.stage_helper.called)
    until(lambda: session.dialog is None)
    until(lambda: window._closed)
    installer.stage_helper.assert_called_once()
    handoff.finish.assert_called_once_with(True)
    updates.prepare_installer.assert_called_once()


@pytest.mark.parametrize("job_name", ("scanner", "analysis"))
def test_update_cancels_running_library_job(window, update_offer, monkeypatch, job_name):
    session, installer, updates = update_offer
    handoff = installer.stage_helper.return_value
    handoff.process.poll.return_value = None

    class RunningJob:
        def __init__(self):
            self.cancelled = False

        def isRunning(self):
            return not self.cancelled

        def cancel(self):
            self.cancelled = True

    job = RunningJob()
    monkeypatch.setattr(window._work, job_name, job)
    if job_name == "scanner":
        monkeypatch.setattr(window._work, "scan_active", True)
    window.updateCapsule.click()
    session.dialog.confirm.click()
    until(lambda: job.cancelled)
    until(lambda: window._closed)
    installer.stage_helper.assert_called_once()
    handoff.finish.assert_called_once_with(True)


@pytest.mark.parametrize("action", ("close", "update"))
def test_exit_interrupts_native_analysis_reads_and_resumes_only_pending(
    window, app_module, update_offer, tmp_path, monkeypatch, action,
):
    import os

    if os.name != "nt":
        pytest.skip("Windows synchronous read cancellation")
    import _winapi
    import msvcrt

    import numpy as np
    import soundfile as sf

    from soundexplorer_services import workers

    wait_results(window, 0)
    window._work.set_gpu_enabled(False)
    window._settings.update(enable_gpu_analysis=False, auto_play=False)
    folder = tmp_path / "music library"
    folder.mkdir()
    for i in range(12):
        sf.write(folder / f"{i:02}.wav", np.linspace(-0.4, 0.2, 4800 + i), 48000)
    workers.Scanner([str(folder)], window.db).run()
    paths = [row["path"] for row in window.db.pending_analysis()]
    assert len(paths) == 12
    original = workers.stream_waveform_and_prefix
    pipes = {path: os.pipe() for path in paths[2:]}
    entered, interrupted, submitted = [], [], []
    session, installer, _ = update_offer
    handoff = installer.stage_helper.return_value
    handoff.process.poll.return_value = None

    def stall(path, *args, **kwargs):
        if path not in pipes:
            return original(path, *args, **kwargs)
        # The writer stays open until after shutdown. Only the OS cancellation
        # request from the app can release this synchronous read.
        entered.append(path)
        try:
            _winapi.ReadFile(msvcrt.get_osfhandle(pipes[path][0]), 1)
        except OSError as error:
            interrupted.append((path, error.winerror))
            raise
        raise AssertionError("Unexpected pipe data")

    def state(path):
        return window.db.get_by_path(path)["analysis_state"]

    monkeypatch.setattr(workers, "stream_waveform_and_prefix", stall)
    window._start_background_analysis()
    job = window._analysis_coordinator
    try:
        until(lambda: len(entered) >= 2 and all(state(p) == "ready" for p in paths[:2]))
        before = {p: dict(window.db.get_by_path(p)) for p in paths[:2]}
        assert job.isRunning() and any(state(p) == "pending" for p in paths[2:])
        if action == "update":
            handoff.finish.side_effect = lambda commit: submitted.append(
                (commit, job.isRunning(), window._io_shutdown.isRunning(), len(window.db.pending_analysis()))
            )
            window.updateCapsule.click()
            session.dialog.confirm.click()
        else:
            window.close()
        until(lambda: window._closed and not window.isVisible())
        assert not job.isRunning()
        assert sorted(interrupted) == sorted((p, 995) for p in entered)  # ERROR_OPERATION_ABORTED
        assert submitted == ([(True, False, False, 10)] if action == "update" else [])
        with persisted_library(window) as db:
            assert all(db.get_by_path(p)["analysis_state"] == "pending" for p in paths[2:])
            assert all(dict(db.get_by_path(p)) == row for p, row in before.items())
        assert app_module.RUNTIME_PATHS.config_file.exists()
        assert app_module.RUNTIME_PATHS.layout_file.exists()
    finally:
        for _, writer in pipes.values():
            os.close(writer)
        until(lambda: not job.isRunning())
        for reader, _ in pipes.values():
            os.close(reader)

    resumed = []

    def record(path, *args, **kwargs):
        resumed.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(workers, "stream_waveform_and_prefix", record)
    # The frontend fixture normally suppresses automatic startup recovery.
    monkeypatch.setattr(app_module.MainWindow, "_resume_interrupted_work", lambda w: w._work.resume())
    reopened = app_module.MainWindow()
    reopened.show()
    try:
        until(lambda: len(resumed) >= 10 and reopened._analysis_coordinator is None)
        assert sorted(resumed) == sorted(paths[2:])
        assert all(dict(reopened.db.get_by_path(p)) == row for p, row in before.items())
        assert all(reopened.db.get_by_path(p)["analysis_state"] == "ready" for p in paths)
        assert reopened.db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        reopened.close()
        until(lambda: reopened._closed)


def test_close_timeout_keeps_workspace_usable_and_can_retry(window, monkeypatch, tmp_path):
    from threading import Event

    from soundexplorer_services import workers

    wait_results(window, 0)
    entered, release = Event(), Event()

    def uninterruptible(*args, **kwargs):
        entered.set()
        release.wait(5)
        raise OSError("offline")

    monkeypatch.setattr(workers, "stream_waveform_and_prefix", uninterruptible)
    window.db.upsert_many([dict(sample(tmp_path / "held.wav"), analysis_state="pending")])
    window._start_background_analysis()
    job = window._analysis_coordinator
    try:
        until(entered.is_set)
        assert not window.close() and not window.close()
        assert window.feedback.timer.interval() > 3000
        window._lifecycle._deadline = 0
        until(lambda: not window._closing)
        assert job.isRunning() and window.isEnabled() and window.isVisible()
        assert "try closing again" in window.statusBar().currentMessage()
        assert window._io_shutdown is None and not window._search.closed and not window.player._closed
        assert window._work.watch_timer.isActive()
        assert not window.close()
    finally:
        release.set()
    until(lambda: window._closed)
    with persisted_library(window) as db:
        assert len(db.pending_analysis()) == 1


@pytest.mark.parametrize("action", ("close", "update"))
def test_exit_aborts_if_last_analysis_batch_cannot_be_saved(window, update_offer, tmp_path, monkeypatch, action):
    import sqlite3
    from threading import Event

    import numpy as np
    import soundfile as sf

    from soundexplorer_services import workers

    wait_results(window, 0)
    path = tmp_path / "complete.wav"
    sf.write(path, np.linspace(-0.5, 0.3, 4800), 48000)
    window.db.upsert_many([dict(sample(path), analysis_state="pending")])
    computed, release = Event(), Event()
    analyze = workers.AnalysisCoordinator._analyze

    def delayed_result(self, *args, **kwargs):
        result = analyze(self, *args, **kwargs)
        computed.set()
        release.wait(5)
        return result

    monkeypatch.setattr(workers.AnalysisCoordinator, "_analyze", delayed_result)
    monkeypatch.setattr(workers.AudioDatabase, "update_analysis_batch", MagicMock(side_effect=sqlite3.OperationalError()))
    session, installer, _ = update_offer
    handoff = installer.stage_helper.return_value
    handoff.process.poll.return_value = None
    window._start_background_analysis()
    job = window._analysis_coordinator
    try:
        until(computed.is_set)
        if action == "update":
            window.updateCapsule.click()
            session.dialog.confirm.click()
        else:
            assert not window.close()
        until(lambda: job._stop)
    finally:
        release.set()
    until(lambda: not window._closing)
    assert job.shutdown_failed and window.isEnabled() and window.isVisible()
    assert window._io_shutdown is None and len(window.db.pending_analysis()) == 1
    if action == "update":
        handoff.finish.assert_called_once_with(False)
        assert "save analysis" in session.dialog.error.text()
    else:
        assert "save analysis" in window.statusBar().currentMessage()


def test_update_save_failure_keeps_workspace_open(window, update_offer, monkeypatch):
    session, installer, updates = update_offer
    handoff = installer.stage_helper.return_value
    handoff.process.poll.return_value = None
    monkeypatch.setattr(window._lifecycle._preferences, "save_layout", MagicMock(side_effect=[False, True]))
    window.updateCapsule.click()
    session.dialog.confirm.click()
    until(lambda: session.dialog.error.isVisible())
    handoff.finish.assert_called_once_with(False)
    assert window.isVisible() and not window._closing and session.offer
    assert session.dialog.confirm.text() == "Retry"


@pytest.mark.parametrize("reason", ["timeout", "exited", "cancel"])
def test_update_aborts_while_reader_is_blocked(window, update_offer, monkeypatch, reason):
    session, installer, _ = update_offer
    handoff = installer.stage_helper.return_value
    handoff.process.poll.return_value = None
    job = MagicMock()
    job.isRunning.return_value = True
    monkeypatch.setattr(window._work, "analysis", job)
    window.updateCapsule.click()
    session.dialog.confirm.click()
    try:
        until(lambda: job.cancel.called)
        assert not window.close() and not window._closed
        assert "Stopping" in session.dialog.progress.message.text()
        handoff.finish.assert_not_called()
        if reason == "timeout":
            window._lifecycle._deadline = 0
        elif reason == "exited":
            handoff.process.poll.return_value = 1
        else:
            session.dialog.later.click()
        until(lambda: handoff.finish.called)
        handoff.finish.assert_called_once_with(False)
        assert window.isVisible() and window.isEnabled() and not window._closing
        assert window._io_shutdown is None and not window._search.closed and not window.player._closed
        assert window._work.watch_timer.isActive()
        if reason == "cancel":
            assert session.dialog is None
        else:
            assert session.dialog.error.isVisible() and session.dialog.confirm.text() == "Retry"
            session.dialog.reject()
        job.isRunning.return_value = False
        QTest.qWait(75)
        assert window.isVisible() and not window._closed
        handoff.finish.assert_called_once_with(False)
    finally:
        job.isRunning.return_value = False


def test_update_slow_save_does_not_block_or_commit_after_timeout(window, update_offer, monkeypatch):
    import threading

    session, installer, _ = update_offer
    handoff = installer.stage_helper.return_value
    handoff.process.poll.return_value = None
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    owner = threading.get_ident()
    workers = []

    def delayed(*args, **kwargs):
        workers.append(threading.get_ident())
        entered.set()
        release.wait(3)
        finished.set()
        return True

    with monkeypatch.context() as patch:
        prefs = window._lifecycle._preferences
        patch.setattr(prefs, "save_layout", delayed)
        patch.setattr(prefs, "save_config", MagicMock())
        window.updateCapsule.click()
        session.dialog.confirm.click()
        try:
            until(entered.is_set)
            assert workers[0] != owner and not finished.is_set()
            assert "Saving" in session.dialog.progress.message.text()
            window._lifecycle._deadline = 0
            until(lambda: session.dialog.error.isVisible())
            assert not window._closing and window.isEnabled()
        finally:
            release.set()
        until(finished.is_set)
        QTest.qWait(60)
        prefs.save_config.assert_not_called()
        handoff.finish.assert_called_once_with(False)
        assert not window._closed


@pytest.mark.parametrize("action", ("close", "update"))
def test_timeout_or_helper_exit_during_pool_shutdown_reopens_workspace(window, update_offer, action):
    from threading import Event

    session, installer, _ = update_offer
    handoff = installer.stage_helper.return_value
    handoff.process.poll.return_value = None
    started, release = Event(), Event()

    def blocked():
        started.set()
        release.wait(6)

    window._wave_store._pool.submit(blocked)
    until(started.is_set)
    window.volSld.setValue(37)
    if action == "update":
        window.updateCapsule.click()
        session.dialog.confirm.click()
    else:
        assert not window.close()
    try:
        until(lambda: window._io_shutdown is not None and window._io_shutdown.isRunning())
        if action == "update":
            handoff.process.poll.return_value = 1
        else:
            window._lifecycle._deadline = 0
        until(lambda: hasattr(window, "_replacement"))
        restored = window._replacement
        assert restored._storage_locks and not window._storage_locks
        assert all(lock.isLocked() for lock in restored._storage_locks.values())
        assert restored.isVisible() and restored.isEnabled() and not restored._closing
        assert not restored._search.closed and not restored.player._closed
        assert restored.volSld.value() == 37
        assert ("helper" if action == "update" else "try closing again") in restored.statusBar().currentMessage()
        assert restored._lifecycle.previous_shutdown is window._io_shutdown
        restored.volSld.setValue(52)
    finally:
        release.set()
        until(lambda: window._closed)
        if hasattr(window, "_replacement"):
            window._replacement.close()
            until(lambda: window._replacement._closed)
    assert window._lifecycle._preferences.load_config()["volume_percent"] == 52
    if action == "update":
        handoff.finish.assert_called_once_with(False)
    else:
        handoff.finish.assert_not_called()


def test_update_refresh_replaces_offer_and_requires_consent(window, update_offer, monkeypatch):
    from soundexplorer_ui.update_check import UpdateCheck

    session, installer, updates = update_offer
    original = session.offer
    page = UpdateCheck()
    page.setParent(window)
    page.show()
    updates.prepare_installer.side_effect = updates.UpdateError("Download timed out")
    window.updateCapsule.click()
    session.dialog.confirm.click()
    until(lambda: session.dialog.error.isVisible())
    session.dialog.reject()
    assert "timed out" in page.details.text()
    window.updateCapsule.click()
    assert "timed out" in session.dialog.error.text()
    session.dialog.reject()
    next_release = updates.Release("3.99.10", "new.exe", 512, "1" * 64, ("New target",))
    check = MagicMock(side_effect=[updates.UpdateError("HTTP 429"), (next_release, ("GitHub",))])
    monkeypatch.setattr(updates, "check", check)
    assert page.check_again.isVisible()
    page.check_again.click()
    page.check_again.click()
    until(lambda: not session.busy)
    assert session.offer is original and session.dialog is None and "HTTP 429" in page.details.text()
    assert check.call_count == 1
    page.check_again.click()
    until(lambda: session.dialog is not None)
    assert session.dialog.release is next_release and session.dialog.sources == ("GitHub",)
    assert not session.install_error
    updates.prepare_installer.assert_called_once()
    installer.stage_helper.assert_not_called()
    session.dialog.later.click()
    page.close()


def test_update_recovers_queued_folder_and_file_after_restart(window, update_offer, app_module, tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf

    session, installer, _ = update_offer
    installer.stage_helper.return_value.process.poll.return_value = None
    folder = tmp_path / "New Library"
    folder.mkdir()
    source = tmp_path / "Single Hit.wav"
    for path in (source, folder / "Inside.wav"):
        sf.write(path, np.zeros(4800), 48000)
    work = window._work
    monkeypatch.setattr(work, "_dispatch", MagicMock())
    work.start_scan([str(source), str(folder)])
    window.updateCapsule.click()
    session.dialog.confirm.click()
    until(lambda: window._closed)
    installer.stage_helper.return_value.finish.assert_called_once_with(True)
    db = app_module.AudioDatabase(window.db.path)
    try:
        roots = db.incomplete_scan_candidates()
        assert set(roots) == {app_module.normalize_path(path) for path in (source, folder)}
        scanner = app_module.Scanner(roots, db, recovery=True)
        scanner.run()
        assert db.incomplete_scan_candidates() == []
        assert db.total_count() == 2
        assert db.get_by_path(str(source))["rate"] == 48000
        assert db.get_by_path(str(folder / "Inside.wav"))["rate"] == 48000
        assert db.get_scan_roots() == [str(folder)]
    finally:
        db.conn.close()


def test_manual_update_from_settings_one_confirmation(window, update_offer):
    from PySide6.QtCore import QTimer

    from soundexplorer_ui.update_check import UpdateCheck

    session, installer, updates = update_offer
    updates.prepare_installer.side_effect = updates.UpdateError("offline")
    owner = []

    def confirm():
        settings = QApplication.activeModalWidget()
        owner.append(settings)
        settings.findChild(UpdateCheck).button.click()
        session.dialog.confirm.click()

    QTimer.singleShot(50, confirm)
    timeout = QTimer(window, singleShot=True, interval=3000)
    timeout.timeout.connect(lambda: owner[0].reject() if owner else None)
    timeout.start()
    window._open_settings(page="Updates")
    timeout.stop()
    until(lambda: session.dialog is not None and session.dialog.error.isVisible())
    assert session.dialog.parentWidget() is window
    updates.prepare_installer.assert_called_once()
    installer.stage_helper.assert_not_called()


def test_release_appearance_is_once_and_version_scoped(app_module):
    prefs = app_module.preferences
    prefs.paths.ensure_writable_directories()
    settings = prefs.load_config()
    settings.update(theme="dark", font_family="Arial", font_size=17)
    prefs.apply_release_appearance(settings, "3.6.7")
    assert settings["theme"] == "dark" and settings["font_family"] == "Arial"
    prefs.apply_release_appearance(settings, "3.6.6")
    saved = prefs.load_config()
    assert saved["theme"] == "graphite" and saved["font_family"] == "Inter" and saved["font_size"] == 17
    saved.update(theme="light", font_family="Consolas")
    assert prefs.save_config(saved)
    reopened = prefs.load_config()
    prefs.apply_release_appearance(reopened, "3.6.6")
    assert reopened["theme"] == "light" and reopened["font_family"] == "Consolas"


@pytest.mark.parametrize("action", ["close", "update"])
def test_multiple_library_jobs_survive_workspace_restart(window, app_module, update_offer, tmp_path, monkeypatch, action):
    import numpy as np
    import soundfile as sf

    from soundexplorer_services import library_disks, workers

    wait_results(window, 0)
    window._work.set_gpu_enabled(False)
    window._settings.update(enable_gpu_analysis=False, auto_play=False)
    session, installer, _ = update_offer
    handoff = installer.stage_helper.return_value
    handoff.process.poll.return_value = None
    roots = {n: tmp_path / n for n in "ABC"}
    paths = {}
    for name, root in roots.items():
        db = window.dbmgr.create(name)
        paths[name] = db.path
        root.mkdir()
        for i in range(3):
            sf.write(root / f"{i}.wav", np.linspace(-0.5, 0.5, 4800 + i), 48000)
        if name == "B":
            workers.Scanner([str(root)], db).run()
            workers.AnalysisCoordinator(db.path, settings={"enable_gpu_analysis": False}).run()
            db.queue_analysis(str(root / "2.wav"))
            db.conn.commit()
            keep = dict(db.get_by_path(str(root / "0.wav")))
            assert keep["analysis_state"] == "ready"
        db.conn.close()
    window._populate_lib_list()
    monkeypatch.setattr(library_disks, "source_disks",
                        lambda path, volumes: frozenset({2 if Path(path).is_relative_to(roots["B"]) else 1}))
    player = window.player
    monkeypatch.setattr(player, "_ensure_stream", lambda: True)
    player._output_sr, player._output_ch = 48000, 1
    assert player.load(str(roots["B"] / "0.wav")) and player.play()
    work = window._work
    window._switch_lib("A")
    window._start_scan([str(roots["A"])])
    window._start_background_analysis()
    until(lambda: len(work._active) == 2)
    window._switch_lib("C")
    window._start_scan([str(roots["C"])])
    window._switch_lib("B")
    until(lambda: not work._probes)
    assert paths["C"] in work._scan_queue
    jobs = list(work._active.values())
    assert len(jobs) == 2 and all(job.isRunning() for job in jobs)
    if action == "update":
        session_host = []
        handoff.finish.side_effect = lambda commit: session_host.append((commit, any(j.isRunning() for j in jobs)))
        window.updateCapsule.click()
        session.dialog.confirm.click()
    else:
        window.close()
    until(lambda: window._closed)
    assert all(not job.isRunning() for job in jobs)
    if action == "update":
        assert session_host == [(True, False)]
    for name in "AC":
        db = app_module.AudioDatabase(paths[name])
        try:
            assert db.incomplete_scan_candidates()
        finally:
            db.conn.close()

    monkeypatch.setattr(app_module.MainWindow, "_resume_interrupted_work", lambda w: w._work.resume())
    reopened = app_module.MainWindow()
    reopened.show()
    resumed = reopened._work
    try:
        until(lambda: bool(resumed._active))
        until(lambda: not resumed._active and not resumed._analysis_queue and not resumed._scan_queue)
        for name, path in paths.items():
            db = app_module.AudioDatabase(path)
            try:
                assert db.conn.execute("SELECT count(*) FROM files WHERE analysis_state='ready'").fetchone()[0] == 3
                assert not db.incomplete_scan_candidates()
                assert db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                if name == "B":
                    assert dict(db.get_by_path(str(roots["B"] / "0.wav"))) == keep
            finally:
                db.conn.close()
    finally:
        reopened.close()
        until(lambda: reopened._closed)


def test_maintenance_filters_exports_and_retries_only_selected_failures(window, tmp_path, monkeypatch):
    from soundexplorer_ui import management

    with window.db.conn:
        window.db.conn.executemany(
            "INSERT INTO files(path,name,analysis_state,analysis_error) VALUES(?,?,?,?)",
            [(str(tmp_path / f"take{i}.wav"), "take", "unreadable" if i else "failed", "Example") for i in range(501)],
        )
    dialog = management.Maintenance(window)
    dialog.show()
    dialog.failures()
    assert dialog.table.rowCount() == 500 and dialog.next_page.isEnabled()
    dialog.next_page.click()
    assert dialog.table.rowCount() == 1
    dialog.search.setText("take0.wav")
    assert dialog.table.rowCount() == 1
    out = tmp_path / "failed.json"
    monkeypatch.setattr(management.QFileDialog, "getSaveFileName", lambda *_: (str(out), ""))
    dialog.export_button.click()
    assert [row["path"] for row in json.loads(out.read_text(encoding="utf-8"))["failures"]] == [str(tmp_path / "take0.wav")]
    retry = MagicMock()
    monkeypatch.setattr(window._work, "start_scan", retry)
    dialog.table.selectRow(0)
    dialog.retry_button.click()
    retry.assert_called_once_with([str(tmp_path / "take0.wav")])
    dialog.close()


def test_duplicate_workspace_cannot_recover_active_database(window, app_module, monkeypatch):
    critical = MagicMock()
    monkeypatch.setattr(app_module.QMessageBox, "critical", critical)
    window.db.begin_scan_sessions(["active"], "first")
    duplicate = app_module.MainWindow()
    assert duplicate.startup_error and not hasattr(duplicate, "dbmgr")
    critical.assert_called_once()
    assert window.db.conn.execute("SELECT status FROM scan_sessions").fetchone()[0] == "running"


def test_close_releases_all_workspace_connections_before_unlock(window, monkeypatch):
    import sqlite3

    wait_results(window, 0)
    connections = (window.db.conn, window.coldb.conn, window.search_history.conn, window.dbmgr._meta)
    paths = [Path(db.execute("PRAGMA database_list").fetchone()[2]) for db in connections]
    unlock = window._unlock_storage
    verified = []

    def check_unlock():
        for db in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                db.execute("SELECT 1")
        verified.append(True)
        unlock()

    monkeypatch.setattr(window, "_unlock_storage", check_unlock)
    window.close()
    until(lambda: window._closed)
    assert verified == [True] and not window._storage_locks
    for path in paths:
        path.rename(path.with_suffix(".closed")).rename(path)
