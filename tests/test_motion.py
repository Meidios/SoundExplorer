"""Interrupt and sample the real Qt transitions without sleeping for individual frames."""

from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt, QVariantAnimation
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from test_frontend import app_module, mapped_sound, until, wait_results, window  # noqa: F401
from test_takes import loaded  # noqa: F401

from soundexplorer_core.creation import Selection
from soundexplorer_core.layers import composition, layer
from soundexplorer_ui import motion, theme
from soundexplorer_ui.creation_timeline import Arrangement
from soundexplorer_ui.spotting import add_picks


@pytest.fixture(autouse=True)
def animations(monkeypatch):
    monkeypatch.setattr(motion, "system_reduces_motion", lambda: False)


def scene(name):
    return composition([layer(dict(label=f"{name} {i}", path=f"hit{i}.wav", rate=48000, start=0, end=24000,
                                   anchor=0, frames=24000, channels=2, speed=1., reverse=False, gain=0.,
                                   processing={"bands": [], "channel": 0}), None) for i in (1, 2)])


@pytest.mark.parametrize("count", (4, 5, 6, 8))
def test_create_never_blanks_the_last_locked_card(app_module, count):  # noqa: F811
    ui = Arrangement()
    ui._settings = {"reduce_motion": False}
    ui.resize(193 * count, 268)
    ui.show()
    QApplication.processEvents()
    c = ui.canvas
    old = [scene("Initial") for _ in range(count)]
    locked = frozenset({count - 1})
    ui.display(old, {}, False, Selection(), True, locked)
    assert c.entering and c.animation.duration() == motion.PANEL_MS + (count - 1) * c.delay
    c.finish_transition()
    title = c.cell(0, 0)
    title.setHeight(22)

    def frame():
        # Match the transition's viewport origin. A separate widget grab rounds
        # fractional pixel offsets a second time at e.g. 150% display scaling.
        image = ui.viewport().grab().toImage()
        scale = image.devicePixelRatio()
        return tuple(image.copy(QRect((rect.topLeft() + c.pos()) * scale, rect.size() * scale))
                     for rect in (title, c.card(count - 1)))

    previous_label, original = frame()
    changed = [scene("Changed") for _ in range(count - 1)] + old[-1:]
    ui.display(changed, {}, False, Selection(), True, locked)
    assert c.entering and 0 < c.delay <= 44 and c.animation.duration() <= 460
    assert c.snapshot_clip.contains(c.cell(0, 0).center())
    labels = []
    for ms in (0, 16, 40, 70, 120, 160, 240):
        c.animation.setCurrentTime(ms)
        label, last = frame()
        labels.append(label)
        assert last == original
        assert c.hit(c.play_rect(count - 1).center()) == (count - 1, -2)
    c.animation.setCurrentTime(c.animation.duration())
    final_label, last = frame()
    assert last == original
    assert final_label != previous_label and labels[0] == previous_label and labels[-1] == final_label
    assert labels[2] != final_label
    ui.display(old, {}, False, Selection(), restore=True, locked=locked)
    assert c.outgoing is not None
    QTest.mouseClick(c, Qt.LeftButton, pos=c.cell(0, 0).center())
    assert c.outgoing is None
    ui._settings["reduce_motion"] = True
    ui.display(old, {}, False, Selection(), True, locked)
    assert not c.changed and not c.outgoing and c.animation.state() == QVariantAnimation.Stopped
    ui.close()


def test_variation_scan_moves_down_without_flashing_or_restarting(app_module):  # noqa: F811
    ui = Arrangement()
    ui._settings = {"reduce_motion": False}
    ui.resize(800, 500)
    ui.show()
    QApplication.processEvents()
    c = ui.canvas
    old = [scene("Original"), scene("Variant"), scene("Locked")]
    locked = frozenset({2})
    ui.display(old, {}, True, Selection(), True, locked)
    c.finish_transition()

    def change(value):
        variant = scene("Variant")
        for item in variant["layers"]:
            item["curves"] = {"pan": [value, -value, 0.]}
        ui.display([old[0], variant, old[2]], {}, True, Selection(), locked=locked)

    change(.25)
    assert c.changed == {(1, 0), (1, 1)} and c.sweep.running
    assert not c.entering and c.outgoing is None
    initial = [c.grab(c.cell(1, row)).toImage() for row in range(2)]
    locked_pixels = c.grab(c.card(2)).toImage()
    c.sweep.setCurrentTime(72)
    assert c.grab(c.cell(1, 0)).toImage() != initial[0]
    assert c.grab(c.cell(1, 1)).toImage() == initial[1]
    change(.5)
    assert c.sweep.currentTime() == 72
    c.sweep.setCurrentTime(210)
    assert c.grab(c.cell(1, 0)).toImage() == initial[0]
    assert c.grab(c.cell(1, 1)).toImage() != initial[1]
    assert c.grab(c.card(2)).toImage() == locked_pixels
    c.sweep.setCurrentTime(c.sweep.duration())
    assert not c.changed
    assert [c.grab(c.cell(1, row)).toImage() for row in range(2)] == initial
    ui._settings["reduce_motion"] = True
    change(.75)
    assert not c.changed and not c.sweep.running
    ui.close()


def test_card_animation_reuses_only_visible_artwork_and_keeps_modes_separate(app_module, monkeypatch):  # noqa: F811
    ui = Arrangement()
    ui._settings = {"reduce_motion": False}
    ui.resize(800, 460)
    ui.show()
    QApplication.processEvents()
    c = ui.canvas
    calls = []
    paint = c.paint_layer

    def track(*args):
        calls.append(args[2]["label"])
        paint(*args)

    monkeypatch.setattr(c, "paint_layer", track)
    batch = [scene(str(i)) for i in range(17)]
    peaks = {}
    ui.display(batch, peaks, False, Selection(), True)
    QApplication.processEvents()
    c.animation.setCurrentTime(24)
    ui.viewport().grab()
    assert set(calls) == {"0 1", "0 2"}
    c.finish_transition()
    ui.viewport().grab()
    assert 1 < len(c.cards[False]) <= 5
    calls.clear()
    ui.display([scene("Reference")], {}, True, Selection(), restore=True)
    c.finish_transition()
    ui.viewport().grab()
    assert set(calls) == {"Reference 1", "Reference 2"}
    calls.clear()
    ui.display(batch, peaks, False, Selection(), restore=True)
    for ms in (30, 95, 140, 270, c.animation.duration()):
        c.animation.setCurrentTime(ms)
        ui.viewport().grab()
    assert not calls
    ui.focus_group(Selection().click(0, 1))
    ui.viewport().grab()
    assert set(calls) == {"0 1", "0 2"}
    ui.horizontalScrollBar().setValue(ui.horizontalScrollBar().maximum())
    ui.viewport().grab()
    assert 0 not in c.cards[False] and len(c.cards[False]) <= 5
    ui.close()


def test_sidebar_slide_both_directions_and_interruptions(window):  # noqa: F811
    w = window
    wait_results(w, 0)
    w.resize(1480, 850)
    w._settings["reduce_motion"] = False
    QApplication.processEvents()
    for trigger, panel, direction in ((w.bSidebar, w.sidebar, -1), (w.bToggleInfo, w.infoPanel, 1)):
        trigger.setChecked(True)
        QApplication.processEvents()
        sizes = panel.parentWidget().sizes()
        QTest.mouseClick(trigger, Qt.LeftButton)
        slide = trigger._panel_slide
        assert not panel.isVisible() and slide.isVisible() and slide.direction == direction
        assert slide.testAttribute(Qt.WA_TransparentForMouseEvents)
        slide.progress.setCurrentTime(42)
        partial = slide.progress.level
        assert 0 < partial < 1 and not slide.image.isNull()
        QTest.mouseClick(trigger, Qt.LeftButton)
        assert panel.isVisible() and slide.image is None and not slide.isVisible()
        assert panel.graphicsEffect().opacity() == pytest.approx(partial, abs=.001)
        QApplication.processEvents()
        assert not w.grab().isNull()
        slide.progress.setCurrentTime(slide.progress.duration())
        assert panel.graphicsEffect() is None and panel.parentWidget().sizes() == sizes
        QTest.mouseClick(trigger, Qt.LeftButton)
        slide.progress.setCurrentTime(slide.progress.duration())
        assert slide.isHidden() and slide.image is None
        w._settings["reduce_motion"] = True
        QTest.mouseClick(trigger, Qt.LeftButton)
        assert panel.isVisible() and panel.graphicsEffect() is None and not slide.progress.running
        w._settings["reduce_motion"] = False


@pytest.mark.parametrize("palette", tuple(theme.PALETTES))
def test_chrome_changes_and_immediate_reentry(window, palette):  # noqa: F811
    w = window
    wait_results(w, 0)
    w.resize(1300, 770)
    w._settings.update(theme=palette, reduce_motion=False)
    theme.apply(w)
    QApplication.processEvents()
    active = palette != "contrast"
    switch = w.viewSwitch
    w.bCreate.setChecked(True)
    if active:
        switch._slide.setCurrentTime(32)
        if palette == "signal":
            # The target is checked but still outside the accent. Its label must stay visible.
            image = w.bCreate.grab().toImage()
            assert any(image.pixelColor(x, y).lightness() > 100
                       for x in range(image.width() // 2, image.width() - 4)
                       for y in range(4, image.height() - 4))
    else:
        assert switch._progress == 2
    w.bList.setChecked(True)
    tabs = w.ucsBrowser.tabs
    tabs.setCurrentIndex(2)
    if active:
        tabs._slide.setCurrentTime(32)
    assert not tabs.grab().isNull()
    w.feedback.showMessage("First")
    assert bool(w.feedback._fade.state() == QVariantAnimation.Running) == active
    w.feedback._fade.setCurrentTime(55)
    w.feedback._dismiss()
    w.feedback.showMessage("Second")
    assert w.feedback.currentMessage() == "Second" and w.feedback._opacity.opacity() == 1
    w.feedback.clearMessage()
    assert w.feedback.isHidden()
    fold = w.sectionButtons[1]
    fold.click()
    if active:
        w._sidebar_animation.setCurrentTime(60)
        fold._fold.setCurrentTime(60)
        assert 0 < fold._fold.level < 1
    fold.click()
    until(lambda: w._sidebar_animation is None and not fold._fold.running)
    assert not w.folderTree.graphicsEffect() and w.folderTree.isVisible()


def test_metadata_fold_survives_reversal_page_change_and_unload(loaded):  # noqa: F811
    w = loaded
    w.resize(1320, 830)
    w.bToggleInfo.setChecked(True)
    w._settings["reduce_motion"] = False
    QApplication.processEvents()
    panel = w.infoPanel
    _, button, body, _ = panel._sections["File"]
    button.click()
    button._fold.setCurrentTime(48)
    partial = body.maximumHeight()
    assert 0 < partial < body.sizeHint().height() and body.graphicsEffect()
    button.click()
    assert body.maximumHeight() == partial
    tabs = w.ucsBrowser.tabs
    tabs.setCurrentIndex(2)
    tabs.setCurrentIndex(0)
    assert not w.ucsBrowser.pages.graphicsEffect() and not panel.grab().isNull()
    until(lambda: not button._fold.running)
    assert body.isVisible() and not body.graphicsEffect()
    button.click()
    button._fold.setCurrentTime(30)
    panel._empty()
    assert not button._fold.running and body.isHidden() and not body.graphicsEffect()
    assert body.maximumHeight() == 16777215


def test_personal_filter_reentry_releases_snapshots(window):  # noqa: F811
    w = window
    wait_results(w, 0)
    w.resize(1300, 800)
    w._settings["reduce_motion"] = False
    filters = w.personalFilters
    parent = filters.parentWidget()
    filters.change("personal", "hit", True)
    QApplication.processEvents()
    chip = filters.chips.itemAt(0).widget()
    assert chip._emphasis.geometry() == chip.rect()
    chip.click()
    old = parent.findChild(motion._Departure)
    assert filters.isHidden() and old.isVisible() and old.testAttribute(Qt.WA_TransparentForMouseEvents)
    filters.change("color", "Red", True)
    assert filters.isVisible() and not old.isVisible() and "@Red" in w.inp.text()
    filters.clear.click()
    visible = [g for g in parent.findChildren(motion._Departure) if g.isVisible()]
    assert len(visible) == 1 and not w.inp.text()
    visible[0].fade.setCurrentTime(motion.MENU_MS)
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert not parent.findChildren(motion._Departure)
    w._settings["reduce_motion"] = True
    filters.change("personal", "quiet", True)
    filters.clear.click()
    assert filters.isHidden() and not parent.findChildren(motion._Departure)


def test_take_feedback_drag_zone_and_sample_clock(loaded):  # noqa: F811
    w = loaded
    w._settings["reduce_motion"] = False
    wave = w.wav
    w.resize(1300, 800)
    w.bTake.click()
    QApplication.processEvents()

    def hover(point):
        # Route a real move to this waveform even if a previous offscreen
        # window left the global pointer at exactly the same position.
        event = QMouseEvent(QEvent.MouseMove, QPointF(point), QPointF(wave.mapToGlobal(point)),
                            Qt.NoButton, Qt.NoButton, Qt.NoModifier)
        QApplication.sendEvent(wave, event)

    w.takes.edit_take("split", 1, 16000)
    assert wave.edit_edges == {16000} and wave.edit_hint.level == 1
    assert not wave.grab().isNull()
    w.takes.edit_take("merge", 1, 0)
    assert wave.removed_edges == {16000}
    w.takes.edit_take("undo", -1, 0)
    assert wave.edit_edges == {16000}
    wave.select_frames(15000, 17000)
    edge = QPoint(wave.timeline.pixel(15000, wave.width()), wave.height() // 2)
    hover(edge)
    wave.edge_hint.setCurrentTime(80)
    assert wave.hint_edge == "left" and wave.edge_hint.level == 1
    hover(QPoint(wave.timeline.pixel(16000, wave.width()), edge.y()))
    wave.edge_hint.setCurrentTime(35)
    assert wave.hint_edge == "left" and 0 < wave.edge_hint.level < 1
    point = QPoint(wave.timeline.pixel(16000, wave.width()), wave.height() - 4)
    hover(point)
    assert wave.hint_range == (15000, 17000) and wave.drag_phase == "hover"
    QTest.mousePress(wave, Qt.LeftButton, pos=point)
    assert wave.drag_phase == "pressed"
    QTest.mouseRelease(wave, Qt.LeftButton, pos=point)
    wave.select_frames(15000, 17000)
    assert not wave.drag_hint.level and wave.hint_range is None
    w._play_from(15100)
    clock = w.player._cursor_timer
    assert clock.isActive() and clock.interval() == 16 and w.player._tmr.interval() == 25
    clock.timeout.emit()
    assert wave._pos == pytest.approx(w.player.current_frame / w.player.frames)
    w._toggle_play()
    assert not clock.isActive() and not w.player._tmr.isActive()
    w._toggle_play()
    w.player.stopped.emit()  # A stale end notification must leave a restarted audition running.
    assert clock.isActive() and w.player._tmr.isActive()
    w._stop()
    assert not clock.isActive() and not w.player._tmr.isActive()
    w._settings["reduce_motion"] = True
    wave._hint((15100, 15200), "preparing")
    assert wave.drag_hint.level == 1 and wave.drag_hint.state() == QVariantAnimation.Stopped
    wave.clear()
    assert not wave.drag_hint.level and not wave.edit_hint.level


def test_short_clip_and_failed_output_do_not_leave_stale_meters_or_clocks(loaded, monkeypatch):  # noqa: F811
    w = loaded
    w.resize(1350, 850)
    w.bToggleInfo.setChecked(True)
    w._settings["reduce_motion"] = False
    QApplication.processEvents()
    graph, player = w.eq.graph, w.player
    player.set_range(0, 240)
    assert player.play(0)
    until(lambda: player._eof_generation == player._generation)
    assert not graph.release.running and graph.spectrum is None
    player._callback(np.empty((512, 2), np.float32), 512, None, None)
    assert graph.release.running and len(graph.peaks) and not player._cursor_timer.isActive()
    graph.release.setCurrentTime(90)
    player.stop()
    assert graph.release.currentTime() == 90
    assert player.play(0)
    assert graph.spectrum is None and not graph.release.running
    monkeypatch.setattr(player, "_ensure_stream", lambda: False)
    assert not player.load(w._loaded_fp)
    assert not player._tmr.isActive() and not player._cursor_timer.isActive()


def test_eq_hold_release_and_random_changes(loaded):  # noqa: F811
    w = loaded
    w.resize(1350, 850)
    w.bToggleInfo.setChecked(True)
    w._settings["reduce_motion"] = False
    QApplication.processEvents()
    graph = w.eq.graph
    assert graph.isVisible()
    block = np.full((1200, 2), .5, np.float32)
    fake = SimpleNamespace(take_monitor=lambda: (48000, [block]))
    graph.monitor(fake)
    peak = graph.peaks.copy()
    block.fill(0)
    graph.monitor(fake)
    assert (graph.held == peak).all() and (graph.peaks < peak).all()
    for _ in range(23):
        graph.monitor(fake)
    assert np.all(graph.held < peak) and np.all(graph.held >= graph.peaks)
    graph.end_monitor(False)
    graph.release.setCurrentTime(135)
    assert graph.spectrum is not None and not graph.grab().isNull()
    graph.end_monitor(True)
    assert graph.spectrum is None and not len(graph.held)
    pos = graph.point(w.eq.bands[1]).toPoint()
    QTest.mousePress(graph, Qt.LeftButton, pos=pos)
    graph.influence.setCurrentTime(50)
    QTest.mouseMove(graph, pos - QPoint(0, 8))
    assert graph.dragging and graph.influence.level and not graph.grab().isNull()
    QTest.mouseRelease(graph, Qt.LeftButton, pos=pos)
    assert not graph.dragging
    original = w.randomizer.capture()
    bands = list(original.bands)
    bands[1] = replace(bands[1], gain=3.)
    w.randomizer.apply(replace(original, bands=tuple(bands), gain=-4.))
    assert graph.changed_bands == {1} and w.feedback._parts == ("-4.00 dB",)
    w._stop()
    graph.monitor(fake)
    w._settings["reduce_motion"] = True
    graph.end_monitor(False)
    assert graph.spectrum is None and not len(graph.peaks)


def test_success_feedback_is_bound_to_the_inserted_ids(loaded):  # noqa: F811
    w = loaded
    w._settings["reduce_motion"] = False
    wait = w.colList
    w.resize(1350, 790)
    w.bToggleInfo.setChecked(True)
    w.sectionButtons[2].setChecked(False)
    cid, _ = w.coldb.create_collection("Motion")
    w._update_col_list()
    until(lambda: wait.isVisible() and w._sidebar_animation is None)
    w._store_collection_paths(cid, [w._loaded_fp])
    assert wait.confirmed == cid and wait.confirm.level
    wait.confirm.snap()
    w._store_collection_paths(cid, [w._loaded_fp])
    assert wait.confirm.level == 0
    tabs = w.ucsBrowser.tabs
    tabs.setCurrentIndex(0)
    add_picks(w)
    assert tabs.confirm.level and tabs.currentIndex() == 0
    tabs.setCurrentIndex(2)
    add_picks(w)
    assert w.clips.arrivals == {w.clips.last_add[0][0]} and w.clips.arrival.level
    assert not w.clips.list.grab().isNull()
    w.clips.undo()
    assert not w.clips.arrivals


def test_space_button_zoom_sweep_and_palette(window, tmp_path):  # noqa: F811
    w = window
    wait_results(w, 0)
    w.resize(1300, 800)
    w._settings.update(auto_play=False, reduce_motion=False)
    paths = [tmp_path / f"Map{i}.wav" for i in range(12)]
    for path in paths:
        sf.write(path, np.zeros(2400), 48000)
    w.db.upsert_many([mapped_sound(path, i) for i, path in enumerate(paths)])
    w._refresh()
    wait_results(w, len(paths))
    w.bSpace.click()
    view = w.space
    until(lambda: view.layer is not None and view._footer_height())
    point = QPointF(*view.xy[1]).toPoint()
    QTest.mouseClick(view, Qt.LeftButton, pos=point)
    assert view.ring.level
    until(lambda: view.neighbors and view.prior_strip is not None)
    view.grab()
    rect = next(r for r, action, value, _ in view.controls if action == "compare" and value != view.current)
    QTest.mouseClick(view, Qt.LeftButton, pos=rect.center().toPoint())
    assert view.ring.level and not view.grab().isNull()
    view.choose(2, feedback=True)
    assert view.prior_strip is not None and not view.neighbors
    view.choose(1)
    assert not view.ring.level and view.prior_strip is None
    old = view.layer
    view.using_ucs = True
    view.recolor(animate=True)
    assert view.prior_layer is old and not view.grab().isNull()
    view.colors_motion.setCurrentTime(80)
    view.solo = int(view.codes[1])
    view.recolor(animate=True)
    assert view.prior_layer is not None and view.count == 6 and not view.grab().isNull()
    view._button_zoom(1.35)
    view.zoom_motion.setCurrentTime(65)
    assert 1 < view.zoom < 1.35 and view.prior_layer is None
    before = view.zoom
    view.zoom_at(view.center, 1.2)
    assert view.zoom_motion.state() == QVariantAnimation.Stopped and view.zoom == pytest.approx(before * 1.2)
    w._settings["reduce_motion"] = True
    view._button_zoom(0)
    assert view.zoom == 1 and not view.offset.any()
    w._settings["reduce_motion"] = False
    view.setFixedHeight(180)
    QApplication.processEvents()
    view.choose(2, feedback=True)
    until(lambda: view.neighbors)
    assert view._footer_height() == 36 and view.prior_strip is None
    view.grab()
    cards = [rect for rect, action, *_ in view.controls if action == "compare"]
    assert cards and all(rect.top() >= view.area.bottom() for rect in cards)
    assert all(view.area.contains(rect) for rect, action, *_ in view.controls if action in ("in", "out", "fit"))
    view.clear()
    assert view.prior_strip is view.prior_layer is None
