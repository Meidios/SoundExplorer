import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import QPoint, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMenu, QMessageBox, QWidget
from test_frontend import app_module, sample, until, wait_results, window  # noqa: F401

from soundexplorer_core.studio import recording
from soundexplorer_services.player import Player
from soundexplorer_ui.creation import drop_variation, open_compound, open_variation
from soundexplorer_ui.results import TableSelection


@pytest.fixture
def sources(window, tmp_path, monkeypatch):  # noqa: F811
    wait_results(window, 0)
    yield from populate(window, tmp_path, monkeypatch)


def populate(w, tmp_path, monkeypatch):
    w._settings["reduce_motion"] = True
    w._settings["auto_play"] = False
    w.resize(1340, 784)
    rng = np.random.default_rng(17)
    names = ["Impact", "Shatter", "Spray", "Crackle", "Shard", "Resonance", "Debris"]
    paths = []
    for i, name in enumerate(names):
        folder = tmp_path / ("Close" if i < 3 else "Far")
        folder.mkdir(exist_ok=True)
        path = folder / f"Ice Magic Hit {name}.wav"
        x = np.arange(36000 + i * 2500) / 48000
        data = (rng.normal(size=len(x)) * .07 + np.sin(2 * np.pi * x * (80 + i * 40)) * .27) * np.exp(-x * (6 + i))
        sf.write(path, data, 48000, subtype="FLOAT")
        paths.append(str(path))
        w.db.upsert(sample(path, len(x) / 48000))
    w._refresh()
    until(lambda: w.tbl.rowCount() == len(names))
    w.tbl.restore_selection(TableSelection(tuple(paths[:2]), paths[0]))

    def stream(player):
        player._output_sr, player._output_ch = 48000, 2
        return True

    monkeypatch.setattr(Player, "_ensure_stream", stream)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: errors.append(text))
    yield w
    assert not errors


def capture(w, name):
    if root := os.getenv("SE_CREATE_PREVIEW"):
        QApplication.processEvents()
        QApplication.processEvents()
        assert w.grab().save(str(Path(root) / (name + ".png")))


def test_create_fade_does_not_show_previous_workspace(window, monkeypatch):  # noqa: F811
    from soundexplorer_ui import motion

    w = window
    wait_results(w, 0)
    w.resize(1200, 760)
    w._settings["reduce_motion"] = False
    monkeypatch.setattr(motion, "system_reduces_motion", lambda: False)
    for previous in (w.bList, w.bSpace):
        previous.click()
        QApplication.processEvents()
        w.bCreate.click()
        effect = w.createWorkspace.graphicsEffect()
        animation = effect.findChild(QVariantAnimation)
        animation.pause()
        QApplication.processEvents()
        # Read the actual first frame. QWidget.grab() would repaint over any stale pixels.
        frame = w.screen().grabWindow(int(w.winId())).toImage()
        assert not frame.isNull()
        canvas = w.createWorkspace.arrangement.canvas
        colors = set()
        for x in range(20, canvas.width() - 20, 12):
            point = canvas.mapTo(w, QPoint(x, canvas.height() // 4)) * frame.devicePixelRatio()
            if frame.rect().contains(point):
                colors.add(frame.pixel(point))
        assert len(colors) == 1
        animation.resume()
        until(lambda: w.createWorkspace.graphicsEffect() is None)


def test_create_workspace_from_selection(sources):
    w = sources
    assert open_variation(w)
    view = w.createWorkspace
    p = view.params
    assert w.bCreate.isChecked() and view.isVisible() and not w.tbl.isVisible()
    assert p.variation and p.matrix.rowCount() == 2 and len(view.scenes) == 5
    before = view.scenes[1]["layers"][0]["curves"]["pitch"]
    p.ranges["gain"][1].setValue(6)
    p.ranges["pan"][1].setValue(5)
    p.ranges["pitch"][1].setValue(4)
    cell = p.matrix.item(1, 3)
    QTest.mouseClick(p.matrix.viewport(), Qt.LeftButton, pos=p.matrix.visualItemRect(cell).center())
    assert cell.checkState() == Qt.Unchecked
    assert "pan" not in view.scenes[2]["layers"][1]["curves"]
    assert view.scenes[1]["layers"][0]["curves"]["pitch"][0] == before[0]
    capture(w, "variation")
    assert not hasattr(view, "apply") and not hasattr(view, "solo")
    assert w.bCreateUndo.isVisible() and w.bCreateRedo.isVisible()
    original = view.scenes
    p.count.setValue(6)
    assert len(view.scenes) == 7
    view.undo.click()
    assert view.scenes is original and p.count.value() == 4
    view.redo.click()
    assert len(view.scenes) == 7 and p.count.value() == 6
    view.undo.click()
    p.generate_button.click()
    assert not view.redo.isEnabled()
    view.undo.click()
    assert view.scenes is original
    w.activateWindow()
    until(w.isActiveWindow)
    c = view.arrangement.canvas
    QTest.mouseClick(c, Qt.LeftButton, pos=c.cell(2, 1).center())
    assert (view.group, view.layer) == (2, 1)
    QTest.keyClick(view.arrangement, Qt.Key_Space)
    until(lambda: view.playing() and view.audition.player._ring_frames > 0)
    QTest.keyClick(view.arrangement, Qt.Key_Space)
    assert not view.playing()
    assert view.source.scene["layers"][0]["mute"] and not view.source.scene["layers"][1]["mute"]
    view.save_button.click()
    clip, = list(w.studio.picks())
    assert clip["compound"]["layers"] == json.loads(json.dumps(view.scenes[2]["layers"]))
    w.bList.click()
    assert w.tbl.isVisible() and view.audition is None and not w.bCreateUndo.isVisible()
    open_compound(w, clip)
    assert len(view.scenes) == 1 and view.scenes[0] == clip["compound"]
    w.bSpace.click()
    assert w.space.isVisible() and not view.isVisible()
    w.bCreate.click()
    assert view.isVisible() and not w.space.isVisible()
    w.bList.click()
    assert w.tbl.isVisible()


def test_keyword_workspace_enter_and_save(sources):
    w = sources
    w.bCreate.click()
    view = w.createWorkspace
    p = view.params
    assert not p.variation
    p.query.setFocus()
    QTest.keyClicks(p.query, "ice magic hit")
    assert p.query.text() == "ice magic hit"
    p.count.setValue(20)
    p.ranges["pitch"][0].setValue(12)
    QTest.keyClick(p.query, Qt.Key_Return)
    assert len(view.scenes) == 20 and all(len(s["layers"]) == 5 for s in view.scenes)
    assert w.tbl.rowCount() == 7 and not w.inp.text()
    assert_parameter_columns(view)
    capture(w, "keyword")
    view.all.click()
    assert len(view.chosen()) == 20
    view.select(1, 0)
    view.save_button.click()
    clip, = list(w.studio.picks())
    assert len(clip["compound"]["layers"]) == 5 and Path(clip["path"]).is_file()
    p.query.setText("notfoundzz")
    previous = view.scenes
    p.generate_button.click()
    assert view.scenes is previous and "0 usable" in w.statusBar().currentMessage()
    p.variation_mode.click()
    assert p.variation and not view.scenes and p.count.value() == 4
    p.search_mode.click()
    assert view.scenes is previous and p.count.value() == 20 and p.query.text() == "notfoundzz"


@pytest.mark.parametrize("reduced", [False, True])
def test_generation_reuses_unlocked_cut_previews(sources, monkeypatch, reduced):
    from soundexplorer_core.layers import source_key
    from soundexplorer_services import creation
    from soundexplorer_ui import motion
    from soundexplorer_ui.generation_progress import GenerationDialog, WaveMatrix

    sources._settings["reduce_motion"] = reduced
    monkeypatch.setattr(motion, "system_reduces_motion", lambda: False)
    sources.bCreate.click()
    view = sources.createWorkspace
    params = view.params
    params.query.setText("ice hit")
    params.count.setValue(3)
    params.items.setValue(2)
    params.random.setChecked(False)
    params.reverse.setValue(100)
    params.normalize.setChecked(True)
    seen, reads, stages = [], [], []
    inspect, display, change = creation.inspect_source, WaveMatrix.set_waveform, GenerationDialog.change_stage

    def read(item):
        reads.append(source_key(item))
        return inspect(item)

    def set_waveform(matrix, values):
        seen.append((stages[-1], values))
        display(matrix, values)

    def change_stage(dialog, title):
        change(dialog, title)
        stages.append(dialog.stage.text())

    monkeypatch.setattr(creation, "inspect_source", read)
    monkeypatch.setattr(WaveMatrix, "set_waveform", set_waveform)
    monkeypatch.setattr(GenerationDialog, "change_stage", change_stage)
    view.generate()
    assert stages == ["Preparing sources", "Normalizing groups", "Building waveforms"]
    assert set(reads) == set(view.peaks) and len(reads) == len(view.peaks)
    keys = [source_key(item) for scene in view.scenes for item in scene["layers"]]
    assert [stage for stage, _ in seen] == (
        ["Preparing sources"] if reduced else ["Preparing sources"] * 2 + ["Building waveforms"] * 4
    )
    for (_, peaks), key in zip(seen, keys[:1] if reduced else keys, strict=True):
        assert np.shares_memory(peaks, view.peaks[key])
        assert np.array_equal(peaks, view.peaks[key][::-1])
    seen.clear()
    reads.clear()
    view.set_locks(frozenset({0}))
    view.generate()
    keys = [source_key(item) for scene in view.scenes[1:] for item in scene["layers"]]
    assert set(reads) == set(keys) and len(reads) == len(keys)
    for (_, peaks), key in zip(seen, keys[:1] if reduced else keys, strict=True):
        assert np.shares_memory(peaks, view.peaks[key])


@pytest.mark.parametrize("escape", [False, True])
def test_generation_progress_and_cancellation(window, monkeypatch, escape):  # noqa: F811
    from threading import Event

    from PySide6.QtWidgets import QProgressBar

    from soundexplorer_ui import motion, theme
    from soundexplorer_ui.batch import BatchDialog
    from soundexplorer_ui.generation_progress import REVEAL_MS, GenerationDialog

    window._settings["reduce_motion"] = False
    monkeypatch.setattr(motion, "system_reduces_motion", lambda: False)
    pending = Event()

    def job(worker):
        worker.stage.emit("Preparing sources")
        worker.progress.emit(2, 8, "Long file name " * 30)
        worker.waveform.emit(np.array([[-.2, .6], [-.8, 1.], [0., 0.]]))
        pending.wait(5)
        worker.check()

    plain = BatchDialog(window, "Export", job)
    assert plain.findChild(QProgressBar) is plain.bar
    assert not plain.windowFlags() & Qt.FramelessWindowHint
    dialog = GenerationDialog(window, "Generate", job)
    matrix = dialog.matrix
    assert dialog.findChild(QProgressBar) is None
    dialog.show()
    assert dialog.windowFlags() & Qt.FramelessWindowHint
    assert dialog.windowTitle() == "Generate" and dialog.cancel.isVisible()
    panel = dialog.grab().toImage()
    assert panel.pixelColor(panel.width() // 2, 6).name() == theme.colors.background
    assert panel.pixelColor(panel.width() // 2, 6).alpha() == 255
    dialog.task.start()
    try:
        until(lambda: matrix.candidates and dialog.count.text() == "03 / 08")
        assert matrix.timer.isActive() and dialog.width() <= 532
        assert dialog.message.toolTip() == "Long file name " * 30
        start = matrix.received
        before, _, _ = matrix._levels(start)
        middle, resolved, _ = matrix._levels(start + REVEAL_MS // 2)
        assert not resolved and not np.array_equal(before, middle)
        expected = matrix._levels(start + REVEAL_MS)[0] > 0
        for delta in (REVEAL_MS + 800, REVEAL_MS + 2000):
            levels, resolved, _ = matrix._levels(start + delta)
            assert resolved and np.array_equal(levels > 0, expected)
        if escape:
            QTest.keyClick(dialog, Qt.Key_Escape)
        else:
            dialog.cancel.click()
        assert dialog.isVisible() and not dialog.cancel.isEnabled() and dialog.task.isInterruptionRequested()
    finally:
        pending.set()
        assert dialog.task.wait(5000)
    until(lambda: not dialog.isVisible())
    assert not matrix.timer.isActive() and dialog.task.error == "Operation stopped."


@pytest.mark.parametrize("late", [False, True])
def test_generation_waveforms_cycle_without_restarting_on_arrival(window, late):  # noqa: F811
    from types import SimpleNamespace

    from soundexplorer_ui.generation_progress import CYCLE_MS, HOLD_MS, MORPH_MS, REVEAL_MS, WaveMatrix

    matrix = WaveMatrix(False)
    now = 0
    matrix.clock = SimpleNamespace(elapsed=lambda: now)
    # The worker may publish before the dialog's first resize.
    matrix.set_waveform(np.array([[0., 1.]]))
    matrix.show()
    try:
        now = 2300 if late else 0
        matrix.set_waveform(np.array([[-1., 0.]]))
        start = max(now, REVEAL_MS + HOLD_MS)

        def field(time):
            nonlocal now
            now = time
            return matrix._wave_field(time)

        first = field(start)
        assert np.all(first[:, 0] > 0) and not first[:, -1].any()
        halfway = field(start + MORPH_MS // 2)
        assert not halfway[:, 0].any() and not halfway[:, -1].any()
        assert np.all(halfway[:, 6:-6] > 0)
        matrix.set_waveform(np.array([[-1., 1.]]))
        assert np.array_equal(field(now), halfway)
        second = field(start + MORPH_MS)
        assert not second[:, 0].any() and np.all(second[:, -1] > 0)
        assert np.all(field(start + CYCLE_MS + MORPH_MS) > 0)
        assert np.array_equal(field(start + 2 * CYCLE_MS + MORPH_MS), first)
        matrix.resize(320, matrix.height())
        assert field(now).shape == (len(matrix.grid_x), matrix.grid_y.size)
        assert np.all(field(start + 4 * CYCLE_MS + MORPH_MS) > 0)
    finally:
        matrix.close()
    assert not matrix.timer.isActive()


def test_generation_reduced_motion_and_error(window, monkeypatch):  # noqa: F811
    from soundexplorer_ui.batch import run_job
    from soundexplorer_ui.generation_progress import GenerationDialog

    window._settings["reduce_motion"] = True
    dialog = GenerationDialog(window, "Generate", lambda worker: None)
    dialog.show()
    matrix = dialog.matrix
    matrix.set_waveform(np.array([[-1., 1.]]))
    original = matrix._levels(0)[0]
    matrix.set_waveform(np.array([[0., 0.]]))
    assert not matrix.timer.isActive()
    assert matrix._levels(0)[1] and np.array_equal(original, matrix._levels(999)[0])
    dialog.close()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, message: errors.append(message))

    def fail(worker):
        raise ValueError("Read failed")

    assert run_job(window, "Generate", fail, dialog_type=GenerationDialog) is None
    assert errors == ["Read failed"]
    assert all(not d.matrix.timer.isActive() for d in window.findChildren(GenerationDialog))


def choose_action(monkeypatch, module, label):
    class Menu(QMenu):
        def exec(self, pos):
            actions = {a.text(): a for a in self.actions()}
            assert actions[label].isEnabled()
            return actions[label]

    monkeypatch.setattr(module, "QMenu", Menu)


def test_create_locks_preserve_exact_groups_on_generate(sources, monkeypatch):
    from test_layers import render

    from soundexplorer_core.layers import source_key
    from soundexplorer_ui import creation

    w = sources
    w.bCreate.click()
    view = w.createWorkspace
    p, canvas = view.params, view.arrangement.canvas
    p.query.setText("ice")
    p.items.setValue(3)
    p.normalize.setChecked(True)
    view.generate()
    original = view.scenes
    audio = render(original[0])
    key = source_key(original[0]["layers"][0])
    thumbnail = view.peaks[key]
    QTest.mouseClick(canvas, Qt.LeftButton, pos=canvas.lock_rect(0).center())
    choose_action(monkeypatch, creation, "Lock group")
    view.context_menu(canvas.cell(2, -1).center())
    assert canvas.locked == view.locked == {0, 2} and p.count.minimum() == 3
    p.count.setValue(1)
    p.items.setValue(2)
    p.ranges["gain"][0].setValue(10)
    assert view.scenes is original and len(original) == 4
    view.generate()
    assert len(view.scenes) == 3 and len(view.scenes[1]["layers"]) == 2
    assert all(view.scenes[i] is original[i] for i in (0, 2))
    p.advanced.click()
    p.item_fields[0].setText("impact")
    p.item_fields[1].setText("crackle")
    view.generate()
    assert all(view.scenes[i] is original[i] for i in (0, 2))
    assert len(view.scenes[0]["layers"]) == 3 and view.peaks[key] is thumbnail
    assert [item["label"].split()[-1] for item in view.scenes[1]["layers"]] == ["Impact", "Crackle"]
    np.testing.assert_array_equal(render(view.scenes[0]), audio)
    view.clear_button.click()
    assert not view.scenes and not view.locked and p.count.minimum() == 1
    view.restore()
    assert view.scenes[0] is original[0] and p.count.minimum() == 3
    p.variation_mode.click()
    assert not view.locked and p.count.minimum() == 1
    p.search_mode.click()
    assert view.locked == {0, 2}
    choose_action(monkeypatch, creation, "Unlock group")
    view.context_menu(canvas.cell(2, 1).center())
    assert view.locked == {0} and p.count.minimum() == 1
    view.generate()
    assert view.scenes[2] is not original[2] and view.scenes[0] is original[0]
    for group in (1, 2):
        view.toggle_lock(group)
    locked = view.scenes
    view.generate()
    assert view.scenes is locked and "Unlock" in w.statusBar().currentMessage()


def test_advanced_search_matches_each_item_and_restores_query_history(sources, monkeypatch):
    from soundexplorer_services import creation

    w = sources
    w.resize(1480, 990)
    w.bCreate.click()
    view = w.createWorkspace
    p = view.params
    calls = []
    search = creation.run_search

    def track(request, cancel):
        calls.append(request.text)
        return search(request, cancel)

    monkeypatch.setattr(creation, "run_search", track)
    p.advanced.click()
    assert sum(f.isVisible() for f in p.item_fields) == 5
    words = ("", "impact", "spray", "", "crackle")
    for field, word in zip(p.item_fields, words):
        field.setText(word)
    view.generate()
    assert not view.scenes and "Item 1" in w.statusBar().currentMessage()
    p.query.setText("ice")
    QTest.keyClick(p.item_fields[4], Qt.Key_Return)
    assert calls == ["ice", "impact", "spray", "crackle"]
    assert len(view.scenes) == 4 and not w.inp.text() and w.tbl.rowCount() == 7
    for scene in view.scenes:
        assert len({item["path"] for item in scene["layers"]}) == 5
        for item, word in zip(scene["layers"], words, strict=True):
            assert word in item["label"].lower()
    capture(w, "advanced-items")
    before = view.scenes
    p.items.setValue(6)
    assert p.items.value() == 6 and p.item_fields[5].isVisible() and view.scenes is before
    p.item_fields[5].setText("shard")
    p.variation_mode.click()
    p.search_mode.click()
    assert p.item_fields[5].isVisible() and p.item_keywords() == (*words, "shard")
    assert view.applied["items"] == 5 and view.scenes is before
    p.items.setValue(2)
    assert not p.item_fields[2].isVisible()
    p.item_fields[0].setText("notfoundzz")
    view.generate()
    assert view.scenes is before and "Item 1" in w.statusBar().currentMessage()
    p.item_fields[0].setText("impact")
    view.generate()
    assert view.scenes is before and "different recording" in w.statusBar().currentMessage()
    p.query.clear()
    p.item_fields[0].setText("debris")
    view.generate()
    assert view.name.text() == "debris impact" and len(view.scenes[0]["layers"]) == 2
    view.restore()
    assert view.scenes is before and p.query.text() == "ice" and p.item_keywords() == words
    view.reapply()
    assert p.item_keywords() == ("debris", "impact") and not p.query.text()
    p.advanced.click()
    p.query.setText("ice")
    view.generate()
    assert not p.item_panel.isVisible() and view.sources.item_pools is None
    view.restore()
    assert p.advanced.isChecked() and p.item_keywords() == ("debris", "impact")


@pytest.mark.parametrize("variation", [False, True])
def test_group_context_delivery_uses_the_clicked_group_only(sources, monkeypatch, tmp_path, variation):
    from test_layers import render

    from soundexplorer_ui import creation

    w = sources
    if variation:
        assert open_variation(w)
    else:
        w.bCreate.click()
        w.createWorkspace.params.query.setText("ice")
        w.createWorkspace.generate()
    view = w.createWorkspace
    canvas = view.arrangement.canvas
    assert not hasattr(view, "message") and not view.clear_button.icon().isNull()
    target = view.scenes[2]
    view.select_all()
    choose_action(monkeypatch, creation, "Save compound Clip")
    view.context_menu(canvas.cell(2, -1).center())
    saved, = w.studio.picks()
    assert saved["compound"] == json.loads(json.dumps(target))
    view.select(0, 1)
    w.wav.set_transfer_dir(str(tmp_path / "exports"))
    monkeypatch.setattr(creation.LayerExport, "exec", lambda dialog: True)
    choose_action(monkeypatch, creation, "Export WAV…")
    view.context_menu(canvas.cell(2, 0).center())
    assert view.selection == {2} and view.selected.rows is None
    mix, = (tmp_path / "exports").glob("*_Mix.wav")
    assert len(list(mix.parent.glob("*_L*.wav"))) == len(target["layers"])
    np.testing.assert_allclose(sf.read(mix)[0], render(target), atol=1e-6)
    sent = []
    w._settings["mcp_reaper"] = True
    monkeypatch.setattr(creation.reaper_bridge, "context", lambda *_: {"stems": True})
    monkeypatch.setattr(creation, "send_stems", lambda w, parent, clips, *_: sent.extend(clips) or True)
    view.select(1, 1)
    choose_action(monkeypatch, creation, "Send to DAW…")
    view.context_menu(canvas.cell(2, -1).center())
    assert len(sent) == len(target["layers"])
    np.testing.assert_allclose(sum(sf.read(c["path"])[0] for c in sent), render(target), atol=1e-6)


def test_independent_batches_clear_locks_and_history(sources, monkeypatch):
    from soundexplorer_ui import creation

    w = sources
    w.bCreate.click()
    view = w.createWorkspace
    p, canvas = view.params, view.arrangement.canvas
    p.query.setText("ice magic")
    p.count.setValue(2)
    p.items.setValue(3)
    p.ranges["pitch"][0].setValue(7)
    view.generate()
    view.select(0, 2)
    view.name.setText("Broken ice")
    p.strength.setValue(72)
    p.variation_mode.click()
    assert not view.scenes and not view.undo.isEnabled() and p.strength.value() == 100
    p.search_mode.click()
    created = view.scenes
    assert len(created) == 2 and p.strength.value() == 72 and not view.undo.isEnabled()
    assert view.applied["strength"] == 100
    assert (view.group, view.layer) == (0, 2)
    choose_action(monkeypatch, creation, "Make variations…")
    canvas.customContextMenuRequested.emit(canvas.cell(1, -1).center())
    assert p.variation and len(view.scenes) == 5 and p.ranges["pitch"][0].value() == 3
    assert view.scenes[0] == created[1]
    assert not view.undo.isEnabled() and view.name.text() == "Broken ice"
    view.name.setText("Sparkle")
    QTest.mouseClick(canvas, Qt.LeftButton, pos=canvas.lock_rect(3).center())
    assert canvas.locked == view.locked == {3}
    capture(w, "locked")
    locked, unlocked = view.scenes[3], view.scenes[2]
    p.ranges["gain"][0].setValue(10)
    p.matrix.item(1, 2).setCheckState(Qt.Unchecked)
    p.generate_button.click()
    assert view.scenes[3] is locked and view.scenes[2] != unlocked
    monkeypatch.setattr(QInputDialog, "getText", lambda *args: ("Sparkle", True))
    p.save_preset()
    p.strength.setValue(20)
    p.load_preset(1)
    assert view.scenes[3] is locked and p.strength.value() == 100
    p.count.setValue(1)
    assert len(view.scenes) == 4 and view.scenes[3] is locked
    p.search_mode.click()
    assert view.scenes is created and view.name.text() == "Broken ice" and not view.locked
    assert p.count.value() == 2 and p.count.minimum() == 1 and p.ranges["pitch"][0].value() == 7
    view.clear_button.click()
    assert not view.scenes and not view.sources and not view.peaks and not view.name.text()
    assert not view.save_button.isEnabled() and p.query.text() == "ice magic"
    p.variation_mode.click()
    assert view.scenes[3] is locked and view.name.text() == "Sparkle" and p.count.minimum() == 3
    assert p.matrix.item(1, 2).checkState() == Qt.Unchecked
    view.clear_button.click()
    assert not view.scenes and not view.locked and p.matrix.rowCount() == 0
    assert p.matrix.isHidden() and p.matrix_title.isHidden()
    capture(w, "empty-variation")
    view.undo.click()
    assert view.scenes[3] is locked and view.locked == {3}
    view.redo.click()
    assert not view.scenes
    view.undo.click()
    choose_action(monkeypatch, creation, "Unlock group")
    canvas.customContextMenuRequested.emit(canvas.cell(3, -1).center())
    assert not view.locked and p.count.minimum() == 1
    view.undo.click()
    assert view.locked == {3}
    view.redo.click()
    view.generate()
    assert view.scenes[3] != locked
    p.search_mode.click()
    assert not view.scenes
    view.undo.click()
    assert view.scenes is created and (view.group, view.layer) == (0, 2)
    view.redo.click()
    view.generate()
    assert len(view.scenes) == 2


def test_create_layer_show_in_list(sources, monkeypatch, tmp_path):
    from soundexplorer_ui import creation

    w = sources
    w.db.upsert_many([sample(tmp_path / f"Ambient {i}.wav") for i in range(640)])
    w._refresh()
    wait_results(w, 647)
    w.tbl.verticalScrollBar().setValue(0)
    w.bCreate.click()
    view = w.createWorkspace
    view.params.query.setText("ice magic")
    view.generate()
    scenes = view.scenes
    canvas = view.arrangement.canvas
    choose_action(monkeypatch, creation, "Show in List")
    path = scenes[1]["layers"][2]["path"]
    assert w.tbl.model().position(path) >= 640
    canvas.customContextMenuRequested.emit(canvas.cell(1, 2).center())
    assert w.bList.isChecked() and w.tbl.get_selected_paths() == [path]
    assert w.tbl.viewport().rect().intersects(w.tbl.visualRect(w.tbl.currentIndex()))
    assert w.tbl.verticalScrollBar().value() > 0
    until(lambda: w.infoPanel.path == path)
    assert len(w._tabs) == 1
    w.inp.setText("notfoundzz")
    wait_results(w, 0)
    w.bCreate.click()
    assert view.scenes is scenes
    canvas.customContextMenuRequested.emit(canvas.cell(1, 2).center())
    wait_results(w, 647)
    assert w.tbl.get_selected_paths() == [path] and not w.inp.text()
    assert w._tabs[0].search_text == "notfoundzz"


def test_create_library_menu_stays_open_for_multiple_selections(sources):
    w = sources
    for name in ("Second", "Third"):
        w.dbmgr.create(name).conn.close()
    w._populate_lib_list()
    w.bCreate.click()
    p = w.createWorkspace.params
    menu = p.scope.menu()
    second, third = [item for item in menu.actions() if not item.isChecked()]
    (original,) = p.databases()
    QTest.mouseClick(p.scope, Qt.LeftButton)
    until(menu.isVisible)
    for item, count in ((second, 2), (third, 3), (second, 2)):
        QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(item).center())
        assert menu.isVisible()
        assert p.scope.text() == f"Libraries ({count})"
    assert set(p.databases()) == {original, third.data()}
    menu.setActiveAction(second)
    QTest.keyClick(menu, Qt.Key_Space)
    assert menu.isVisible() and second.isChecked()
    QTest.keyClick(menu, Qt.Key_Return)
    assert menu.isVisible() and not second.isChecked()
    QTest.keyClick(menu, Qt.Key_Escape)
    assert not menu.isVisible()
    QTest.mouseClick(p.scope, Qt.LeftButton)
    until(menu.isVisible)
    assert set(p.databases()) == {original, third.data()}
    QTest.mouseClick(menu, Qt.LeftButton, pos=QPoint(-10, -10))
    assert not menu.isVisible()


def test_show_in_list_uses_create_library_even_for_duplicate_paths(sources, monkeypatch):
    from soundexplorer_ui import creation

    w = sources
    w._settings["auto_play"] = False
    other = w.dbmgr.create("Second")
    paths = [Path(x) for x in w.tbl.get_selected_paths()]
    other.upsert_many([sample(path) for path in paths])
    other.conn.close()
    w._populate_lib_list()
    w.bCreate.click()
    view = w.createWorkspace
    for item in view.params.menu.actions():
        item.setChecked(item.text() == "Second")
    view.params.query.setText("ice magic")
    view.params.items.setValue(2)
    view.generate()
    layer = view.scenes[0]["layers"][1]
    assert layer["database"] != w.db.path
    choose_action(monkeypatch, creation, "Show in List")
    canvas = view.arrangement.canvas
    canvas.customContextMenuRequested.emit(canvas.cell(0, 1).center())
    wait_results(w, 2)
    assert w._lib_name == "Second" and w.tbl.get_selected_paths() == [layer["path"]]
    assert w.libList.currentItem().data(Qt.UserRole) == "Second"


def test_preset_envelopes_and_delivery(sources, monkeypatch, tmp_path):
    w = sources
    assert open_variation(w)
    view = w.createWorkspace
    p = view.params
    p.matrix.item(0, 2).setCheckState(Qt.Unchecked)
    p.ranges["pan"][1].setValue(3)
    p.pitch_mode.setCurrentIndex(1)
    monkeypatch.setattr(QInputDialog, "getText", lambda *args: ("Motion", True))
    p.save_preset()
    p.ranges["pan"][1].setValue(1)
    p.matrix.item(0, 2).setCheckState(Qt.Checked)
    p.pitch_mode.setCurrentIndex(0)
    p.load_preset(1)
    item = view.scenes[1]["layers"][0]
    assert p.bypass(0) == ["gain"] and "gain" not in item["curves"]
    assert item["pitch_mode"] == "Pitch Shift" and len(item["curves"]["pan"]) == 3
    view.save()
    saved, = list(w.studio.picks())
    assert not hasattr(view, "open_button")
    open_compound(w, saved)
    assert len(view.scenes) == 1 and view.scenes[0] == saved["compound"]
    assert not any(hasattr(view, key) for key in ("detail", "envelopes", "reverse", "gain", "pan", "offset"))
    assert saved["compound"]["layers"][0] == json.loads(json.dumps(item))
    sent = []
    w._settings["mcp_reaper"] = True
    w.wav.set_transfer_dir(str(tmp_path / "transfer"))
    monkeypatch.setattr("soundexplorer_ui.creation.reaper_bridge.context", lambda *_: {"stems": True})
    monkeypatch.setattr("soundexplorer_ui.creation.send_stems", lambda w, parent, clips, *_: sent.extend(clips) or True)
    view.send_button.click()
    assert len(sent) == 2 and all(c["speed"] == 1 and c["gain"] == 0 for c in sent)
    np.testing.assert_allclose(sf.read(saved["path"])[0], sum(sf.read(c["path"])[0] for c in sent), atol=1e-6)


def test_scope_normalize_and_multi_select(sources, tmp_path, monkeypatch):
    w = sources
    w.bCreate.click()
    view = w.createWorkspace
    p = view.params
    p.query.setText("ice magic hit")
    for choice in p.menu.actions():
        choice.setChecked(False)
    view.generate()
    assert not view.scenes and "choose a library" in w.statusBar().currentMessage()
    p.menu.actions()[0].setChecked(True)
    p.items.setValue(3)
    assert not hasattr(p, "folder")
    p.advanced.click()
    for field, text in zip(p.item_fields, ("impact", "shatter", "spray")):
        field.setText(text)
    p.normalize.setChecked(True)
    p.random.setChecked(False)
    view.generate()
    assert len(view.scenes) == 4
    assert all(Path(item["path"]).parent == tmp_path / "Close" for s in view.scenes for item in s["layers"])
    c = view.arrangement.canvas
    QTest.mouseClick(c, Qt.LeftButton, Qt.ControlModifier, c.cell(2, -1).center())
    assert view.selection == {0, 2}
    QTest.mouseClick(c, Qt.LeftButton, Qt.ShiftModifier, c.cell(1, -1).center())
    assert view.selection == {1, 2}
    view.save()
    clips = list(w.studio.picks())
    assert len(clips) == 2
    for clip in clips:
        assert 20 * np.log10(np.abs(sf.read(clip["path"])[0]).max()) == pytest.approx(-1, abs=1e-4)
    directory = Path(clips[0]["path"]).parent
    existing = set(directory.iterdir())

    def failed(*args):
        raise ValueError("test write failed")

    monkeypatch.setattr(w.studio, "save", failed)
    view.save()
    assert w.statusBar().currentMessage() == "test write failed"
    assert set(directory.iterdir()) == existing and list(w.studio.picks()) == clips


@pytest.fixture
def chinese_sources(app_module, tmp_path, monkeypatch):  # noqa: F811
    from soundexplorer_ui.i18n import set_language

    app_module.RUNTIME_PATHS.ensure_writable_directories()
    assert app_module.save_config(dict(app_module.load_config(), language="zh_CN"))
    w = app_module.MainWindow()
    try:
        w._work._cancel_first_paint()
        w.show()
        QApplication.processEvents()
        yield from populate(w, tmp_path, monkeypatch)
    finally:
        w.close()
        QApplication.processEvents()
        set_language("en")


def assert_parameter_columns(view):
    QApplication.processEvents()
    p = view.params
    assert not view.side.horizontalScrollBar().maximum()
    for column in ((p.count, p.length, p.strength), (p.items, p.reverse, p.pitch_mode)):
        assert all(field.isVisible() and field.accessibleName() for field in column)
        assert len({(field.mapTo(p, QPoint()).x(), field.width()) for field in column}) == 1
    assert abs(p.count.width() - p.items.width()) <= 1
    assert p.pitch_mode.width() >= p.pitch_mode.minimumSizeHint().width()
    assert p.presets.width() > p.count.width()


def test_create_parameter_layout_and_presets(chinese_sources, tmp_path, monkeypatch):
    from soundexplorer_ui import theme

    w = chinese_sources
    other = w.dbmgr.create("Extra")
    path = tmp_path / "Ice Magic Hit Tail.wav"
    sf.write(path, np.random.default_rng(8).normal(0, .02, 96000), 48000)
    other.upsert(sample(path, 2))
    other.conn.close()
    w._settings.update(theme="graphite", graphite_accent_color="#a8ddfd")
    theme.apply(w)
    w.resize(1450, 1210)
    w.bCreate.click()
    view = w.createWorkspace
    p = view.params
    for library in p.menu.actions():
        library.setChecked(True)
    assert len(p.databases()) == 2
    p.query.setText("hit")
    p.items.setValue(8)
    p.count.setValue(9)
    assert p.reverse.value() == 0
    for key, value, points in (("pitch", 7.1, 1), ("offset", 77, 1), ("gain", 1.8, 8),
                               ("pan", 72, 7), ("tone", 5.2, 7)):
        p.ranges[key][0].setValue(value)
        p.ranges[key][1].setValue(points)
    QTest.keyClick(p.query, Qt.Key_Return)
    assert len(view.scenes) == 9 and all(len(scene["layers"]) == 8 for scene in view.scenes)
    assert all(not item["reverse"] for scene in view.scenes for item in scene["layers"])
    assert_parameter_columns(view)
    capture(w, "creation-zh")
    w.resize(980, 660)
    capture(p, "parameters-zh")
    p.count.setFocus()
    for field in (p.items, p.length, p.reverse, p.strength, p.pitch_mode):
        QTest.keyClick(w.focusWidget(), Qt.Key_Tab)
        assert w.focusWidget() == field
    p.reverse.setValue(20)
    saved = p.values(0)
    monkeypatch.setattr(QInputDialog, "getText", lambda *args: ("Hit", True))
    p.save_preset()
    p.reverse.setValue(0)
    p.trim.click()
    assert not p.length.isEnabled()
    p.pitch_mode.setCurrentIndex(1)
    p.load_preset(1)
    assert p.length.isEnabled() and p.values(0) == saved
    p.variation_mode.click()
    QApplication.processEvents()
    assert p.variation and all(field.isVisible() for field in (p.count, p.strength, p.pitch_mode))
    assert all(not field.isVisible() for field in (p.items, p.length, p.reverse, p.query, p.trim))
    p.search_mode.click()
    assert_parameter_columns(view)
    assert p.values(0) == saved


def test_chinese_creation_and_narrow_window(chinese_sources):
    w = chinese_sources
    assert w.bCreate.text() == "创作" and open_variation(w)
    view = w.createWorkspace
    p = view.params
    for key, points in (("gain", 5), ("pitch", 4), ("pan", 5)):
        p.ranges[key][1].setValue(points)
    for row, col in [(0, 2), (1, 3), (1, 4)]:
        p.matrix.item(row, col).setCheckState(Qt.Unchecked)
    assert p.variation_mode.text() == "变体"
    capture(w, "variation-zh")
    p.search_mode.click()
    p.count.setValue(20)
    p.query.setText("ice magic hit")
    for key in ("gain", "pitch", "pan"):
        p.ranges[key][1].setValue(1)
    p.ranges["pitch"][0].setValue(12)
    QTest.keyClick(p.query, Qt.Key_Return)
    assert len(view.scenes) == 20 and "20 组" in view.meter.toolTip()
    capture(w, "search-zh")
    w.resize(980, 640)
    QApplication.processEvents()
    assert view.side.horizontalScrollBar().maximum() == 0
    assert view.side.viewport().rect().contains(p.generate_button.mapTo(view.side.viewport(), p.generate_button.rect().bottomRight()))
    capture(w, "narrow-zh")
    w.resize(1480, 900)
    p.count.setValue(5)
    p.items.setValue(7)
    p.ranges["pan"][1].setValue(4)
    p.ranges["pitch"][1].setValue(5)
    view.generate()
    view.select(1, 0)
    view.select(1, 4, Qt.ShiftModifier)
    assert view.selected.rows == {0, 1, 2, 3, 4}
    view.select(1, 1, Qt.ControlModifier)
    view.select(1, 3, Qt.ControlModifier)
    assert view.selected.rows == {0, 2, 4} and view.meter.toolTip() == "已选 3 层"
    capture(w, "seven-zh")


def test_list_and_clip_context_actions(sources, monkeypatch, tmp_path):
    w = sources
    target = "Make variations…"

    class ContextMenu(QMenu):
        def exec(self, pos):
            actions = {a.text(): a for a in self.actions()}
            assert "Open Create recipe…" in actions
            if target == "Make variations…":
                assert actions["Create layers from selection…"].isEnabled()
            assert actions[target].isEnabled()
            actions[target].trigger()
            return actions[target]

    monkeypatch.setitem(w._tbl_ctx.__globals__, "QMenu", ContextMenu)
    monkeypatch.setattr("soundexplorer_ui.clip_panel.QMenu", ContextMenu)
    w._tbl_ctx(w.tbl.viewport().rect().center())
    view = w.createWorkspace
    assert view.isVisible() and len(view.scenes) == 5
    view.select_all()
    assert view.selection == {0, 1, 2, 3, 4}
    view.select(3, 1)
    view.save()
    w.bList.click()
    w.ucsBrowser.tabs.setCurrentIndex(2)
    c = w.clips
    until(lambda: c.isVisible() and len(c.rows) == 1)
    c.list.setCurrentRow(0)
    target = "Edit compound Clip…"
    c.context(c.list.rect().center())
    assert view.isVisible() and len(view.scenes) == 1 and view.scenes[0] == c.rows[0]["compound"]
    w.bList.click()
    w.studio.save([recording(path) for path in sorted((tmp_path / "Far").glob("*.wav"))[:2]])
    c.sync()
    c.list.clearSelection()
    for index in (1, 2):
        c.list.item(index).setSelected(True)
    target = "Make variations…"
    monkeypatch.setattr("soundexplorer_ui.creation.import_choice", lambda *_: "replace")
    c.context(c.list.rect().center())
    assert view.isVisible() and len(view.scenes) == 5
    assert {v["path"] for v in view.scenes[0]["layers"]} == {item["path"] for item in c.rows[1:]}


def test_variation_shortcuts_and_current_list_selection(sources, monkeypatch):
    monkeypatch.setattr("soundexplorer_ui.creation.import_choice", lambda *_: "replace")
    w = sources
    assert w.bVariations.isVisible()
    w.bCreate.click()
    view = w.createWorkspace
    view.params.variation_mode.click()
    assert view.params.variation and not view.scenes
    assert view.params.generate_button.text() == "Make variations (2)"
    view.params.generate_button.click()
    assert len(view.scenes) == 5
    w.bList.click()
    paths = w.tbl.get_selected_paths()
    assert drop_variation(w, paths[::-1])
    assert [layer["path"] for layer in view.scenes[0]["layers"]] == paths[::-1]
    w.bList.click()
    w.bVariations.click()
    assert [layer["path"] for layer in view.scenes[0]["layers"]] == paths


def test_seven_stems_and_layer_selection(sources, tmp_path, monkeypatch):
    w = sources
    w.bCreate.click()
    view = w.createWorkspace
    p = view.params
    p.query.setText("ice magic hit")
    p.items.setValue(7)
    p.count.setValue(21)
    p.ranges["pitch"][1].setValue(6)
    p.reverse.setValue(100)
    view.generate()
    c = view.arrangement.canvas
    w._settings["mcp_reaper"] = True
    w.wav.set_transfer_dir(str(tmp_path / "transfer"))
    batches = []
    monkeypatch.setattr("soundexplorer_ui.creation.reaper_bridge.context", lambda *_: {"stems": True})
    monkeypatch.setattr("soundexplorer_ui.creation.send_stems", lambda w, parent, clips, *_: batches.append(clips) or True)
    QTest.mouseClick(c, Qt.LeftButton, pos=c.cell(4, -1).center())
    assert view.group == 4 and view.selected.rows is None
    view.send()
    assert len(batches[0]) == 7
    QTest.mouseClick(c, Qt.LeftButton, pos=c.cell(4, 0).center())
    for i in (2, 4):
        QTest.mouseClick(c, Qt.LeftButton, Qt.ControlModifier, c.cell(4, i).center())
    assert view.selected.rows == {0, 2, 4}
    view.play()
    until(lambda: view.playing() and view.audition.player._ring_frames > 0)
    assert [i for i, item in enumerate(view.source.scene["layers"]) if not item["mute"]] == [0, 2, 4]
    view.send()
    assert len(batches[1]) == 3
    for take, index in zip(batches[1], [0, 2, 4], strict=True):
        np.testing.assert_array_equal(sf.read(take["path"])[0], sf.read(batches[0][index]["path"])[0])
    QTest.mouseClick(c, Qt.LeftButton, pos=c.cell(4, 2).center())
    view.send()
    assert len(batches[2]) == 1
    np.testing.assert_array_equal(sf.read(batches[2][0]["path"])[0], sf.read(batches[0][2]["path"])[0])
    QTest.mouseClick(c, Qt.LeftButton, pos=c.play_rect(4).center())
    until(view.playing)
    assert view.selected.rows is None
    view.stop()
    old = view.scenes
    p.ranges["pan"][0].setValue(38)
    view.send()
    assert view.scenes is old and len(batches[-1]) == 7
    view.generate()
    assert view.scenes is not old and view.applied["amounts"]["pan"][0] == 38
    view.undo.click()
    assert view.scenes is old

def test_create_drag_files_and_drop_takes(request, monkeypatch):
    # The offscreen plugin rejects all drops. Start a second Qt app with a virtual
    # pointer so the test can enter the real drag loop without moving the desktop mouse.
    if not QApplication.instance() or QApplication.platformName() != "minimal":
        subprocess.run(
            [sys.executable, "-c", "from PySide6.QtWidgets import QApplication; import pytest,sys; "
             "app=QApplication(['test','-platform','minimal']); sys.exit(pytest.main(sys.argv[1:]))",
             "-o", "addopts=", "-q", "--tb=short", f"{__file__}::{request.node.name}"],
            check=True, timeout=40,
        )
        return

    from soundexplorer_ui.results import COL_FILENAME

    w = request.getfixturevalue("sources")
    w.move(0, 0)
    table = w.tbl
    path = table.get_selected_paths()[0]
    rows = [dict(path=path, name=Path(path).name, start_frame=i, end_frame=i + 4800, segment_id=f"cut-{i}")
            for i in (50, 7000)]
    table.set_rows(rows, TableSelection((path,), path, keys=("cut-50", "cut-7000")))
    QApplication.processEvents()
    assert table.selection_count() == 2
    delivered = []
    table.delivered.connect(lambda *args: delivered.append(args))

    def move_to(widget):
        point = widget.rect().center()
        QTest.mouseMove(widget, point, 5)
        QTest.mouseRelease(widget, Qt.LeftButton, Qt.NoModifier, point, 5)

    def gesture(widget, point):
        QTest.mousePress(widget, Qt.LeftButton, Qt.NoModifier, point)
        QTest.mouseMove(widget, point + QPoint(QApplication.startDragDistance() + 10, 0))

    def drop_on_tab():
        QTest.mouseMove(table.viewport(), QPoint(42, 30), 5)
        move_to(w.bCreate)

    table.transferStatus.connect(lambda text: QTimer.singleShot(5, drop_on_tab) if "ready" in text else None)
    gesture(table.viewport(), table.visualRect(table.model().index(0, COL_FILENAME)).center())
    until(lambda: w.createWorkspace and w.createWorkspace.scenes)
    view = w.createWorkspace
    assert [item["start"] for item in view.scenes[0]["layers"]] == [50, 7000]
    assert not delivered
    view.params.search_mode.click()
    view.params.query.setText("ice magic hit")
    view.params.items.setValue(7)
    view.generate()
    canvas = view.arrangement.canvas
    received = []

    class Receiver(QWidget):
        def dragEnterEvent(self, event):
            if event.mimeData().hasUrls():
                event.acceptProposedAction()

        def dropEvent(self, event):
            received.append([Path(url.toLocalFile()) for url in event.mimeData().urls()])
            event.acceptProposedAction()

    target = Receiver()
    target.setAcceptDrops(True)
    # Keep the drop target inside the minimal plugin’s tiny virtual screen at high DPI.
    w.move(280, 0)
    target.setGeometry(10, 10, 200, 200)
    target.show()
    QApplication.processEvents()

    def drop_on_target():
        QTest.mouseMove(canvas, QPoint(20, 50), 5)
        move_to(target)

    message = view.report

    def status(text):
        message(text)
        if "Files ready" in text:
            QTimer.singleShot(5, drop_on_target)

    monkeypatch.setattr(view, "report", status)
    header = canvas.cell(0, -1).center()
    gesture(canvas, header)
    until(lambda: len(received) == 1)
    assert len(received[0]) == 7
    for row in (0, 2, 4):
        QTest.mouseClick(canvas, Qt.LeftButton, Qt.ControlModifier, canvas.cell(0, row).center())
    gesture(canvas, canvas.cell(0, 2).center())
    until(lambda: len(received) == 2)
    assert len(received[1]) == 3
    for file, row in zip(received[1], (0, 2, 4), strict=True):
        np.testing.assert_array_equal(sf.read(file)[0], sf.read(received[0][row])[0])
    gesture(canvas, canvas.cell(0, 1).center())
    until(lambda: len(received) == 3)
    assert len(received[2]) == 1 and sf.info(received[2][0]).subtype == "FLOAT"
    folder = received[0][0].parent
    files = set(folder.iterdir())
    gesture(canvas, header)
    QTest.mouseRelease(canvas, Qt.LeftButton, pos=header)
    QTest.mousePress(canvas, Qt.LeftButton, pos=header)
    until(lambda: view.drag_job is None)
    QTest.mouseRelease(canvas, Qt.LeftButton, pos=header)
    assert len(received) == 3 and set(folder.iterdir()) == files
    target.close()


def test_create_numeric_gestures_motion_and_horizontal_scroll(sources, monkeypatch):
    w = sources

    def drag(edit, amount):
        pos = edit.rect().center()
        QTest.mousePress(edit, Qt.LeftButton, pos=pos)
        end = pos - QPoint(0, amount)
        QTest.mouseMove(edit, end)
        QTest.mouseRelease(edit, Qt.LeftButton, pos=end)

    drag(w.spdLabel, 25)
    assert w.player.speed == pytest.approx(1.05)
    drag(w.pitchLabel, -25)
    assert w.player.speed == pytest.approx(1.05 * 2 ** (-.5 / 12))
    assert open_variation(w)
    view = w.createWorkspace
    p, arrangement = view.params, view.arrangement
    canvas = arrangement.canvas
    assert canvas.animation.state() == QVariantAnimation.Stopped
    monkeypatch.setattr("soundexplorer_ui.motion.system_reduces_motion", lambda: False)
    w._settings["reduce_motion"] = False
    p.count.setValue(10)
    view.generate()
    assert canvas.sweep.running and not canvas.entering and canvas.outgoing is None
    until(lambda: not canvas.sweep.running)
    bar = arrangement.horizontalScrollBar()
    assert bar.value() == 0 and bar.maximum() > 0
    event = QWheelEvent(QPoint(20, 40), QPoint(20, 40), QPoint(), QPoint(0, -120),
                        Qt.NoButton, Qt.ShiftModifier, Qt.NoScrollPhase, False)
    QApplication.sendEvent(arrangement.viewport(), event)
    assert bar.value() == round(canvas.column_width)
    field = p.ranges["gain"][0]
    seed = view.seed
    old = field.value()
    drag(field.lineEdit(), 25)
    assert field.value() == pytest.approx(old + .5) and seed == view.seed
    assert view.applied["amounts"]["gain"][0] == field.value()
    QTest.keyClick(field, Qt.Key_Down)
    assert field.value() == pytest.approx(old + .4)
    before = view.scenes
    view.select(0)
    view.select(9, modifiers=Qt.ControlModifier)
    p.count.setValue(3)
    assert view.scenes is not before and view.selection == {0}


def test_create_edits_stay_drafts_until_generate(sources, monkeypatch):
    w = sources
    w.bCreate.click()
    view = w.createWorkspace
    p = view.params
    p.query.setText("ice magic")
    view.generate()
    p.query.setText("hit")
    view.generate()
    view.undo.click()
    assert p.query.text() == "ice magic"
    view.redo.click()
    assert p.query.text() == "hit"
    before, peaks, applied = view.scenes, view.peaks, view.applied
    history = list(view.history)
    view.play_group(1)
    player = view.audition.player
    p.count.setValue(6)
    p.items.setValue(3)
    p.ranges["pan"][1].setValue(8)
    p.pitch_mode.setCurrentIndex(1)
    p.strength.setValue(59)
    p.trim.click()
    monkeypatch.setattr(QInputDialog, "getText", lambda *args: ("Draft", True))
    p.save_preset()
    p.strength.setValue(40)
    QTest.keyClick(p.presets, Qt.Key_Down)
    assert p.presets.currentText() == "Draft" and p.strength.value() == 59
    QTest.qWait(210)
    assert view.scenes is before and view.source.scene is before[1] and view.audition.player is player
    assert view.peaks is peaks and view.applied == applied and view.history == history
    view.select_all()
    assert view.chosen() == before
    view.select(1)
    view.toggle_lock(1)
    assert view.scenes is before
    p.variation_mode.click()
    p.search_mode.click()
    assert view.scenes is before and p.count.value() == 6 and p.strength.value() == 59
    assert p.presets.currentText() == "Draft"
    assert view.applied == applied
    w.bList.click()
    assert view.scenes is before
    w.bCreate.click()
    assert p.count.value() == 6 and view.applied["count"] == 4
    p.generate_button.click()
    assert len(view.scenes) == 6 and len(view.scenes[0]["layers"]) == 3
    assert view.scenes[1] is before[1] and view.applied["strength"] == 59
    view.undo.click()
    assert view.scenes is before and p.count.value() == 4 and view.applied == applied
    assert p.presets.currentIndex() == 0
    view.redo.click()
    assert p.presets.currentText() == "Draft" and len(view.scenes) == 6

@pytest.mark.parametrize("palette", ["dark", "light", "contrast", "graphite", "signal"])
def test_create_card_layout_across_themes(chinese_sources, palette, monkeypatch):
    from soundexplorer_ui import theme

    w = chinese_sources
    w._settings.update(theme=palette, reduce_motion=False)
    monkeypatch.setattr("soundexplorer_ui.motion.system_reduces_motion", lambda: False)
    theme.apply(w)
    w.resize(980, 640)
    QApplication.processEvents()
    assert w.bVariations.isVisible() and w.bVariations.width() >= w.bVariations.minimumSizeHint().width()
    capture(w, f"{palette}-list")
    assert open_variation(w)
    view = w.createWorkspace
    canvas = view.arrangement.canvas
    if palette == "contrast":
        assert canvas.animation.state() == QVariantAnimation.Stopped
    view.select(1, 0)
    until(lambda: canvas.animation.state() == QVariantAnimation.Stopped)
    assert not view.side.horizontalScrollBar().maximum()
    assert canvas.card(1).contains(canvas.cell(1, 0)) and not canvas.cell(1, 0).intersects(canvas.cell(1, 1))
    assert view.send_button.isVisible() and view.save_button.isVisible()
    capture(w, f"{palette}-variation")
    view.params.search_mode.click()
    view.params.pitch_mode.setCurrentIndex(1)
    assert_parameter_columns(view)
    capture(view.params, f"{palette}-parameters")

def test_stem_confirmation_and_old_bridge(sources, tmp_path, monkeypatch):
    w = sources
    assert open_variation(w)
    view = w.createWorkspace
    w._settings["mcp_reaper"] = True
    folder = tmp_path / "stems"
    w.wav.set_transfer_dir(str(folder))
    state = dict(project_name="Confirm.rpp", project_id="fixture", version=1, cursor=3.5, tracks=[])
    monkeypatch.setattr("soundexplorer_ui.creation.reaper_bridge.context", lambda *_: state)
    view.send()
    assert "Update the SoundExplorer Bridge" in w.statusBar().currentMessage() and not list(folder.glob("*.wav"))
    state["stems"] = True
    prompts = []
    monkeypatch.setattr(QMessageBox, "question", lambda parent, title, text: prompts.append(text) or QMessageBox.No)
    view.send()
    assert len(prompts) == 1 and "Confirm.rpp" in prompts[0] and "2 stems on 2 tracks · 2 new tracks" in prompts[0]
    assert not list(folder.iterdir())


def test_create_multi_take_query_manual_cuts_and_sync_preset(sources, tmp_path, monkeypatch):
    from soundexplorer_core.events import Take
    from soundexplorer_core.source_identity import SourceIdentity

    w = sources
    paths = []
    for number in range(2):
        path = tmp_path / f"Quartet {number}.wav"
        x = np.zeros(48000)
        for i, pos in enumerate((2400, 12000, 24000, 36000)):
            x[pos:pos + (i + 1) * 1440] = .2
        sf.write(path, x, 48000, subtype="FLOAT")
        w.db.upsert(sample(path, 1))
        paths.append(path)
    w._settings.update(take_pre_ms=500, take_post_ms=500, region_auto=True)
    w.bCreate.click()
    view = w.createWorkspace
    p = view.params
    p.items.setValue(2)
    p.count.setValue(15)
    p.trim.setChecked(False)
    p.query.setText("quartet")
    assert p.transient_sync.isChecked() and not p.ranges["offset"][0].isEnabled()
    view.generate()
    assert len(view.scenes) == 15
    chosen = set()
    for scene in view.scenes:
        for item in scene["layers"]:
            strikes = [n for n in (2400, 12000, 24000, 36000) if item["start"] <= n < item["end"]]
            assert strikes == [item["anchor"]]
            chosen.update(strikes)
    assert len(chosen) > 1
    before = view.scenes
    p.transient_sync.click()
    assert p.ranges["offset"][0].isEnabled() and view.scenes is before
    view.generate()
    assert all(item["anchor"] == item["start"] for scene in view.scenes for item in scene["layers"])
    assert view.scenes is not before
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("No sync", True))
    p.save_preset()
    p.transient_sync.click()
    p.load_preset(1)
    assert not p.transient_sync.isChecked()
    legacy = p.saved()["No sync"].copy()
    legacy.pop("transient_sync")
    p.restore_values(legacy)
    assert p.transient_sync.isChecked()
    p.query.setText("quartet takes:4 take:55ms-65ms")
    view.generate()
    assert all(item["anchor"] == 12000 for scene in view.scenes for item in scene["layers"])
    p.advanced.click()
    p.item_fields[1].setText("quartet take:85ms-95ms")
    view.generate()
    assert all([item["anchor"] for item in s["layers"]] == [12000, 24000] for s in view.scenes)
    p.advanced.click()
    w._loaded_fp = str(paths[0])
    w._audition._loaded_source = SourceIdentity.from_stat(paths[0].stat())
    w.takes.edits = [([], 0)]
    w.takes.all = [Take(24600, 25400, 24600, 24600, 25000)]
    p.query.setText("quartet")
    view.generate()
    edited = [i for s in view.scenes for i in s["layers"] if i["path"] == str(paths[0])]
    assert len(edited) == 15 and all((i["start"], i["end"]) == (24600, 25400) for i in edited)


def test_original_position_drag_precision_undo_and_delivery(sources, monkeypatch, tmp_path):
    from test_layers import render, worker

    from soundexplorer_core.layers import timeline
    from soundexplorer_services.creation import render_stems
    from soundexplorer_ui import creation

    w = sources
    assert open_variation(w)
    view = w.createWorkspace
    canvas = view.arrangement.canvas
    view.toggle_lock(2)
    before = view.scenes
    locked = before[2]
    QApplication.processEvents()
    drag = []
    canvas.owner.drag_selection.disconnect()
    canvas.owner.drag_selection.connect(lambda: drag.append(True))

    def move(point, dx, cancel=False):
        QTest.mousePress(canvas, Qt.LeftButton, pos=point)
        end = point + QPoint(dx, 0)
        QTest.mouseMove(canvas, end)
        if cancel:
            QTest.keyClick(canvas.owner, Qt.Key_Escape)
        QTest.mouseRelease(canvas, Qt.LeftButton, pos=end)

    cell = canvas.cell(0, 0)
    move(cell.topLeft() + QPoint(20, 10), 23)
    assert drag == [True] and view.scenes is before
    move(cell.center(), 24, cancel=True)
    assert view.scenes is before
    expected = round(24 * canvas.length * 1000 / (cell.width() - 14), 2)
    move(cell.center(), 24)
    assert view.scenes[0]["layers"][0]["offset"] == expected
    assert view.scenes[0]["layers"][1] == before[0]["layers"][1]
    assert view.scenes[1]["layers"][0]["offset"] == pytest.approx(before[1]["layers"][0]["offset"] + expected)
    assert view.scenes[2] is locked and drag == [True]
    assert timeline(view.scenes[0]).placements[0].start == round(expected * 48)
    view.restore()
    assert view.scenes is before
    view.reapply()
    choose_action(monkeypatch, creation, "Set layer offset…")
    monkeypatch.setattr(QInputDialog, "getDouble", lambda *_: (-26.75, True))
    view.context_menu(canvas.cell(0, 0).center())
    original = view.scenes[0]
    plan = timeline(original)
    assert plan.placements[0].start == 0 and plan.placements[1].start == 1284
    view.generate()
    assert view.scenes[0] is original and view.scenes[2] is locked
    view.select(0)
    view.play()
    until(view.playing)
    assert view.source.scene is original
    view.stop()
    view.save()
    clip, = list(w.studio.picks())
    assert clip["compound"]["layers"][0]["offset"] == -26.75
    np.testing.assert_array_equal(sf.read(clip["path"], dtype="float32")[0], render(original))
    stems, _ = render_stems([(0, original, [0, 1])], tmp_path / "stems", "Moving", worker())
    assert sf.info(stems[1]["path"]).frames == plan.frames
    assert not sf.read(stems[1]["path"])[0][:1284].any()
    capture(w, "position")


def test_variation_import_dialog_append_replace_and_cancel(sources, monkeypatch):
    from soundexplorer_ui import creation

    w = sources
    assert open_variation(w)
    view = w.createWorkspace
    view.params.strength.setValue(45)
    view.params.matrix.item(0, 1).setCheckState(Qt.Unchecked)
    view.toggle_lock(2)
    view.move_layer(1, -35.)
    view.name.setText("My layers")
    before = view.scenes
    history = list(view.history)
    view.params.search_mode.click()
    assert not view.scenes
    view.params.items.setValue(3)
    view.params.query.setText("ice magic")
    view.generate()
    created = view.scenes
    canvas = view.arrangement.canvas
    choose_action(monkeypatch, creation, "Make variations…")
    seen = []

    def respond(choice):
        def choose():
            dialog = QApplication.activeModalWidget()
            actions = {b.text(): b for b in dialog.buttons()}
            seen.append({name for name, b in actions.items() if b.isEnabled()})
            capture(dialog, "import-" + choice)
            actions[choice].click()
        QTimer.singleShot(0, choose)

    respond("Cancel")
    view.context_menu(canvas.cell(0, -1).center())
    assert seen == [{"Replace", "Append", "Cancel"}]
    assert view.scenes is created and not view.params.variation
    assert view.inactive[0].scenes is before and view.inactive[1] == history
    respond("Append")
    view.context_menu(canvas.cell(0, -1).center())
    appended = view.scenes
    assert appended[0]["layers"] == before[0]["layers"] + created[0]["layers"]
    assert appended[2] is before[2] and len(appended[1]["layers"]) == 5
    assert view.name.text() == "My layers" and view.params.strength.value() == 45
    assert view.params.bypass(0) == ["offset"]
    assert canvas.hit(canvas.cell(2, 4).center()) == (2, -1)
    view.select(1, 4)
    QTest.keyClick(view.arrangement, Qt.Key_Right)
    assert (view.group, view.layer) == (2, 1)
    view.restore()
    assert view.scenes is before and view.locked == {2}
    view.reapply()
    assert view.scenes is appended
    w.bList.click()
    paths = w.tbl.get_selected_paths()
    respond("Cancel")
    assert not open_variation(w) and w.bList.isChecked() and view.scenes is appended
    respond("Append")
    assert drop_variation(w, paths[:1])
    assert seen[-1] == {"Append", "Cancel"} and len(view.scenes[0]["layers"]) == 6
    assert view.scenes[2] is before[2]
    w.bList.click()
    respond("Replace")
    assert open_variation(w, [recording(paths[0])] * 3)
    assert seen[-1] == {"Replace", "Cancel"} and len(view.scenes[0]["layers"]) == 3
    assert not view.locked
    view.restore()
    assert len(view.scenes[0]["layers"]) == 6 and view.locked == {2}
    view.params.search_mode.click()
    assert view.scenes is created


def test_stagger_returns_on_generate_mode_switch_and_workspace_reentry(sources, monkeypatch):
    w = sources
    w.bCreate.click()
    view = w.createWorkspace
    p, canvas = view.params, view.arrangement.canvas
    p.query.setText("ice")
    p.count.setValue(17)
    p.items.setValue(7)
    p.ranges["pitch"][1].setValue(6)
    w._settings["reduce_motion"] = False
    monkeypatch.setattr("soundexplorer_ui.motion.system_reduces_motion", lambda: False)
    for _ in range(2):
        p.generate_button.click()
        assert canvas.entering and 0 < canvas.delay <= 44
        canvas.animation.setCurrentTime(95)
        assert not view.arrangement.viewport().grab().isNull()
        canvas.finish_transition()
    batch = view.scenes
    w.bList.click()
    w.bCreate.click()
    assert canvas.entering and view.graphicsEffect() is None
    assert view.scenes is batch
    view.start(batch[0], view.peaks, "Variation", preview=True)
    assert canvas.entering
    p.search_mode.click()
    assert canvas.entering and view.scenes is batch
    p.variation_mode.click()
    assert canvas.entering
    p.ranges["pan"][1].setValue(16)
    assert canvas.sweep.running and not canvas.entering and canvas.outgoing is None
    w.bList.click()
    assert not canvas.sweep.running and not canvas.changed
    w._settings["reduce_motion"] = True
    w.bCreate.click()
    assert not canvas.entering and canvas.animation.state() == QVariantAnimation.Stopped


def test_mode_transition_empty_and_rapid_reentry(sources, monkeypatch):
    w = sources
    assert open_variation(w)
    view = w.createWorkspace
    canvas = view.arrangement.canvas
    saved = view.scenes
    monkeypatch.setattr("soundexplorer_ui.motion.system_reduces_motion", lambda: False)
    w._settings["reduce_motion"] = False
    view.params.search_mode.click()
    assert not view.scenes and canvas.outgoing is not None
    assert canvas.animation.state() == QVariantAnimation.Running
    until(lambda: canvas.outgoing is None)
    view.params.variation_mode.click()
    assert view.scenes is saved and canvas.animation.state() == QVariantAnimation.Running
    view.params.search_mode.click()
    view.params.variation_mode.click()
    assert view.scenes is saved
    QTest.mouseClick(canvas, Qt.LeftButton, pos=canvas.cell(0, 0).center())
    assert canvas.outgoing is None and canvas.animation.state() == QVariantAnimation.Stopped
    view.clear_batch()
    assert canvas.outgoing is not None and not view.scenes
    view.restore()
    assert view.scenes is saved
    w._settings["reduce_motion"] = True
    view.params.search_mode.click()
    assert canvas.outgoing is None and canvas.animation.state() == QVariantAnimation.Stopped


def test_create_and_variation_share_slide_and_reduced_motion(sources, monkeypatch):
    from soundexplorer_ui import motion

    w = sources
    monkeypatch.setattr(motion, "system_reduces_motion", lambda: False)
    w._settings["reduce_motion"] = False
    w.bCreate.click()
    params = w.createWorkspace.params
    switch = params.mode_switch
    assert switch.isVisible()
    for button in (params.search_mode, params.variation_mode):
        assert button.objectName() == "viewSegment" and not button.icon().isNull()
    params.variation_mode.click()
    switch._slide.setCurrentTime(40)
    assert params.variation and 0 < switch._progress < 1
    params.search_mode.click()
    until(lambda: switch._progress == 0)
    assert not params.variation
    w._settings["reduce_motion"] = True
    params.variation_mode.click()
    assert params.variation and switch._progress == 1


def test_group_preview_scroll_edit_and_mode_switch(sources):
    w = sources
    w.bCreate.click()
    view = w.createWorkspace
    mixes = w._preview.mixes
    view.params.query.setText("Ice Magic")
    view.params.count.setValue(15)
    view.generate()
    first, last = view.scenes[0], view.scenes[-1]
    until(lambda: mixes.get(first) is not None)
    assert mixes.get(last) is None
    bar = view.arrangement.horizontalScrollBar()
    bar.setValue(bar.maximum())
    until(lambda: mixes.get(last) is not None)
    view.play_group(14)
    player = view.audition.player
    until(lambda: player._ring_frames > 0)
    assert view.source.scene is last and view.source.head is mixes.get(last)
    view.select(14, 0)
    view.play()
    assert view.source.head is None
    view.start(first, view.peaks, "Mix", preview=True)
    assert not player.playing and not player._ring_frames
    until(lambda: mixes.get(view.scenes[1]) is not None)
    view.play_group(1)
    old = view.source
    assert old.head is not None
    view.params.ranges["gain"][0].setValue(9)
    assert view.source is not old and view.source.scene is view.scenes[1]
    assert view.source.head is not old.head
    view.switch()
    view.play_group(0)
    assert view.audition.player is player and view.source.scene is first
    view.clear_batch()
    assert mixes.get(first) is None and not player.playing
    w.bList.click()
    assert view.audition is None and not player._feeder.is_alive()


def test_group_output_handoff_and_resampling(window, app_module, tmp_path, monkeypatch):  # noqa: F811
    from test_streaming_player import _FakeOutputStream

    class Output(_FakeOutputStream):
        opens = 0

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.callback = kwargs["callback"]

    w = window
    wait_results(w, 0)
    monkeypatch.setattr(app_module.sd, "OutputStream", Output)
    device = dict(default_samplerate=44100, max_output_channels=2)
    monkeypatch.setattr(app_module.sd, "query_devices", lambda *a, **kw: device)
    path = tmp_path / "input.wav"
    sf.write(path, np.linspace(.1, .35, 18000, dtype=np.float32), 48000, subtype="FLOAT")
    assert w.player.load(str(path))
    stream = w.player._stream
    assert open_variation(w, [recording(path), recording(path)])
    view = w.createWorkspace
    until(lambda: w._preview.mixes.get(view.scenes[0]) is not None)
    view.play_group(0)
    player = view.audition.player
    assert w.player._stream is None and player._stream is stream
    assert player._output_sr == 44100 and view.source.head is not None
    until(lambda: player._eof_generation == player._generation)
    expected = player._ring_frames
    assert abs(expected - round(18000 * 44100 / 48000)) <= 1
    out = np.zeros((expected, 2), np.float32)
    stream.callback(out, expected, None, None)
    assert np.min(out[64:-64]) > 0
    view.play_group(1)
    view.move_layer(0, 8.)
    view.play_group(0)
    assert view.audition.player is player and Output.opens == 1
    w.bList.click()
    assert w.player._stream is stream and stream.active and Output.opens == 1
    assert w.player.play(0)
    until(lambda: w.player._ring_frames > 0)
    stream.callback(out[:256], 256, None, None)
    assert w.player.current_frame > 0 and out[:256].any()
    w.player.stop()
    other = Player()
    try:
        other.configure_output(w.player._device, 512 if w.player._blocksize != 512 else 256)
        assert not other.take_idle_output(w.player)
        assert w.player._stream is stream and stream.active
        stream.stop()
        other.configure_output(w.player._device, w.player._blocksize)
        assert not other.take_idle_output(w.player)
    finally:
        other.close()
