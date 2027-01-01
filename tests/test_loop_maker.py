import os
import random
import re
from dataclasses import replace
from itertools import product
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel
from test_frontend import app_module, sample, until, wait_results, window  # noqa: F401

from soundexplorer_core.loop_analysis import assess, candidates
from soundexplorer_core.loops import CURVES, Loop, LoopReader, Program, preview_program
from soundexplorer_core.metadata import read_wave_layout
from soundexplorer_core.monitor import Monitor
from soundexplorer_core.source_identity import SourceIdentity
from soundexplorer_core.studio import recording
from soundexplorer_services.delivery import ExportOptions, export_take
from soundexplorer_services.file_tasks import RegionTransfer
from soundexplorer_services.player import Player
from soundexplorer_ui import theme
from soundexplorer_ui.delivery import ExportDialog
from soundexplorer_ui.loop_controls import ClipNameDialog
from soundexplorer_ui.loop_maker import LoopMaker
from soundexplorer_ui.results import TableSelection

RATE = 48000


def version(take):
    return SourceIdentity.from_stat(os.stat(take["path"]))


def fixture_audio(path, channels=2):
    x = np.arange(RATE * 3) / RATE
    a = 0.18 * np.sin(2 * np.pi * 61.3 * x) + 0.07 * np.cos(2 * np.pi * 89.2 * x)
    samples = np.column_stack([a, -a] * (channels // 2)).astype("float32")
    sf.write(path, samples, RATE, subtype="FLOAT", format="WAVEX")
    return recording(path), samples


@pytest.mark.parametrize("curve", CURVES)
@pytest.mark.parametrize("fade", [0, 2, 937, 33013])
def test_period_matches_stream_and_wav(tmp_path, fade, curve):
    take, data = fixture_audio(tmp_path / "loop.wav", 6)
    loop = Loop(167, 141372, fade, curve)
    clip = loop.clip(take, (0, len(data)), version(take))
    program = Program.from_clip(clip)
    with sf.SoundFile(take["path"]) as source:
        reader = LoopReader(source, program)
        rendered = np.concatenate([reader.read(31), reader.read(65432), reader.read(loop.frames)])
        reader.seek(program.origin + loop.frames - 11)
        np.testing.assert_array_equal(reader.read(100), rendered[-11:])
    np.testing.assert_array_equal(rendered[:loop.frames - fade], data[167 + fade:141372 - fade])
    if fade:
        t = np.linspace(0, 1, fade)[:, None]
        if curve == "S-curve":
            t = t * t * (3 - 2 * t)
        wa, wb = (np.cos(t * np.pi / 2), np.sin(t * np.pi / 2)) if curve == "Equal power" else (1 - t, t)
        np.testing.assert_allclose(rendered[-fade:], data[loop.end - fade:loop.end] * wa + data[167:167 + fade] * wb,
                                   atol=1e-7)
    np.testing.assert_array_equal(rendered[:, 0], -rendered[:, 1])
    opts = ExportOptions(template="{source}_x_{index}", zero=True, pre=10, post=20, fade_in=60, fade_out=70)
    path = export_take(clip, tmp_path / "out", 4, opts, lambda: False)
    assert path.name == "loop_x_004.wav"
    assert read_wave_layout(Path(take["path"]))[20:24] == read_wave_layout(path)[20:24]
    np.testing.assert_array_equal(sf.read(path, dtype="float32")[0], rendered)


@pytest.mark.parametrize("reverse", [True, False])
def test_transitions_all_directions_and_self(tmp_path, reverse):
    take, audio = fixture_audio(tmp_path / "transitions.wav", 4)
    shared, fade = 70, 480
    loops = [Loop(i, i + 30000, fade, "S-curve", shared) for i in (70, 40000, 88000)]
    rendered = {}
    for i, loop in enumerate(loops):
        clip = loop.clip(dict(take, reverse=reverse), (0, len(audio)), version(take))
        path = export_take(clip, tmp_path / "out", i, ExportOptions(), lambda: False)
        data = sf.read(path, dtype="float32")[0]
        assert len(data) == 30000 - fade
        rendered[loop] = data
    joins = list(product(loops, repeat=2))
    sequence = [loop for pair in joins for loop in pair]
    program, start = preview_program(sequence, version(take), reverse)
    assert start == (program.frames - 1 if reverse else 0)
    with sf.SoundFile(take["path"]) as reader:
        stream = LoopReader(reader, program)
        preview = np.concatenate([stream.read(157), stream.read(5021), stream.read(program.frames)])
    if reverse:
        preview = preview[::-1]
    frames = loops[0].frames
    assert len(preview) == len(joins) * frames * 2
    for pair, (a, b) in zip(preview.reshape(9, frames * 2, 4), joins, strict=True):
        np.testing.assert_array_equal(pair, np.concatenate((rendered[a], rendered[b])))
        ref = audio[shared + fade - 1:shared + fade + 1]
        np.testing.assert_array_equal(pair[frames - 1:frames + 1], ref[::-1] if reverse else ref)
    assert all(loop.fade == fade and loop.bridge == shared for loop in program.loops)


def test_candidates_periodic_ambient_and_transient(tmp_path):
    path = tmp_path / "low.wav"
    sine = np.sin(2 * np.pi * np.arange(RATE * 2) / 1200) * 0.45
    sf.write(path, np.column_stack((sine, -sine)), RATE, subtype="FLOAT")
    take = dict(recording(path), start=143, anchor=143, end=95000)
    results = candidates(take, version(take), 24133, 0, "Linear", 5, False, lambda: None)
    assert len(results) == 5
    for c in results:
        assert c.seam.periodic and c.seam.score > 95
        assert c.seam.crossing and c.seam.correlation > 0.99
        assert take["start"] <= c.loop.start < c.loop.end <= take["end"]
        assert c.loop.frames % 1200 <= 1 or c.loop.frames % 1200 == 1199
    rng = np.random.default_rng(19)
    noise = rng.normal(0, 0.045, (len(sine), 4))
    noise[:, 3] = 0.15
    sf.write(path, noise, RATE, subtype="FLOAT")
    take = dict(recording(path), start=143, anchor=143, end=95000)
    results = candidates(take, version(take), 23017, 679, "Equal power", 5, True, lambda: None)
    assert len(results) == 5 and all(r.loop.frames == 23017 for r in results)
    assert all(not c.seam.periodic and not c.seam.crossing for c in results)
    with sf.SoundFile(path) as reader:
        before = assess(reader, Loop(0, RATE))
    noise[RATE - 1, 3] = -0.95
    sf.write(path, noise, RATE, subtype="FLOAT")
    with sf.SoundFile(path) as reader:
        after = assess(reader, Loop(0, RATE))
    assert after.jump > 1 and after.transient > before.transient and after.score < before.score


def test_silent_short_cancel_and_stale(tmp_path):
    path = tmp_path / "silent.wav"
    sf.write(path, np.zeros((2000, 2)), RATE)
    take = recording(path)
    identity = version(take)
    assert not candidates(take, identity, 512, 0, "Linear", 3, True, lambda: None)

    def cancel():
        raise InterruptedError

    with pytest.raises(InterruptedError):
        candidates(take, identity, 512, 0, "Linear", 3, True, cancel)
    for bad in (Loop(-1, 512), Loop(0, 3, 2), Loop(0, 10, 1), Loop(0, 10, 5, bridge=0), Loop(0, 10, 2, bridge=1999)):
        with pytest.raises(ValueError):
            bad.validate(0, 2000)
    clip = Loop(0, 2000, 23).clip(take, (0, 2000), identity)
    with pytest.raises(InterruptedError):
        export_take(clip, tmp_path / "out", 1, ExportOptions(), lambda: True)
    os.utime(path, ns=(identity.mtime_ns, identity.mtime_ns + 2000000000))
    with pytest.raises(ValueError, match="changed"):
        export_take(clip, tmp_path / "out", 1, ExportOptions(), lambda: False)
    with pytest.raises(ValueError, match="changed"):
        candidates(take, identity, 512, 0, "Linear", 3, True, lambda: None)
    assert not list((tmp_path / "out").iterdir())


@pytest.mark.parametrize("rate,speed", [(44100, 1), (48000, 1.333), (96000, 0.72)])
def test_resampled_period_exact_frames_and_gain(tmp_path, rate, speed):
    take, data = fixture_audio(tmp_path / "monitors.wav")
    loop = Loop(300, 127141, 1607, "Equal power")
    clip = loop.clip(dict(take, gain=-6, reverse=True, speed=speed), (0, len(data)), version(take))
    opts = ExportOptions(rate=rate, channels="Channel 1", subtype="PCM_24")
    out = export_take(clip, tmp_path / "out", 1, opts, lambda: False)
    info = sf.info(out)
    assert (info.samplerate, info.channels, info.subtype) == (rate, 1, "PCM_24")
    samples = sf.read(out)[0]
    assert len(samples) == round(loop.frames * rate / (RATE * speed))
    assert max(abs(samples)) < 0.18
    assert abs(samples[0] - samples[-1]) < 0.003


@pytest.fixture
def editor(window, tmp_path, monkeypatch):  # noqa: F811
    w = window
    wait_results(w, 0)
    w._settings["auto_play"] = False
    path = tmp_path / "Field recording.wav"
    fixture_audio(path)
    w.db.upsert(sample(path, 1))
    w._refresh()
    wait_results(w, 1)

    def stream(player):
        player._output_sr, player._output_ch = RATE, 2
        return True

    monkeypatch.setattr(Player, "_ensure_stream", stream)
    w.tbl.restore_selection(TableSelection((str(path),), str(path)))
    w._request_preview(False, 0)
    until(lambda: w.player.ok and not w._preview.pending)
    w.wav.select_frames(100, 125160)
    w.wav.sync_frame = 121
    w.bLoop.setChecked(True)
    w.player.configure_monitor(replace(w.player.options, skip=True, length=.1, match=True, mute=(2,)))
    w._play_from(341)
    take = w._audition.current_take()
    dialog = LoopMaker(w, take, version(take))
    dialog.show()
    try:
        until(lambda: dialog.view.data is not None)
        yield dialog
    finally:
        dialog.reject()
        dialog.deleteLater()


def name_clips(editor, name="", *, update=False, cancel=False):
    seen = []

    def respond():
        dialog = QApplication.activeModalWidget()
        if not isinstance(dialog, ClipNameDialog):
            if dialog:
                dialog.reject()
            return
        dialog.name.setText(name)
        preview = dialog.preview if dialog.count > 1 else None
        seen.append((dialog.name.placeholderText(), preview.toPlainText() if preview else "", dialog.labels()))
        if preview and (root := os.getenv("SE_LOOP_PREVIEW")):
            dialog.grab().save(os.path.join(root, f"loop-names-{editor.w._settings.get('theme')}.png"))
        dialog.buttons.button(QDialogButtonBox.Cancel if cancel else QDialogButtonBox.Save).click()

    QTimer.singleShot(0, respond)
    (editor.update_button if update else editor.save_button).click()
    assert len(seen) == 1
    return seen[0]


def test_edit_preview_restore_and_clip(editor, tmp_path):
    d = editor
    w = d.w
    assert not w.player.playing and w.player.current_frame == w.player._rng_s
    original = d.current
    d.start.setValue(115)
    d.end.setValue(125159)
    d.undo.click()
    assert d.current.start == 115 and d.current.end == original.end
    d.undo.click()
    assert d.current == original
    d.curve.setCurrentText("Equal power")
    d.fade.setValue(6.5)
    d.play_button.click()
    player = d.audition.player
    until(lambda: player._ring_frames >= 4800)
    assert player._frame == 0
    assert player.options.mute == (2,) and not player.options.skip and not player.options.match
    assert not hasattr(d, "ab") and not hasattr(d, "name") and not hasattr(d, "export_button")
    assert not hasattr(d, "lead") and not hasattr(d, "seam_button")
    assert not any(hasattr(d, name) for name in ("to", "mode", "all_button", "channel", "inspect_button", "units"))
    assert not d.play_mode.isEnabled()
    assert player.playing and player.frames == original.end - original.start - 312
    assert name_clips(d, "Cancel", cancel=True)[0] == "Field recording Loop"
    assert not list(w.studio.picks())
    name_clips(d, "Armour")
    clip, = list(w.studio.picks())
    assert Loop.from_clip(clip) == d.current and clip["label"] == "Armour"
    d.reject()
    assert not w.player.playing and w.player.loop
    assert w.wav.timeline.selection == (100, 125160) and w.wav.sync_frame == 121
    assert w.player.options.match and w.player.options.skip and w.player.options.mute == (2,)
    assert w.player.options.length == .1 and w.player._program is None
    reopened = LoopMaker(w, clip, version(clip))
    try:
        assert reopened.current == d.current
        reopened.start.setValue(104)
        assert name_clips(reopened, "Edited", update=True)[0] == "Armour"
        updated, = list(w.studio.picks())
        assert updated["start"] == 104 and updated["id"] == clip["id"] and updated["label"] == "Edited"
    finally:
        reopened.reject()
    w._audition.play_take(updated, autoplay=False)
    until(lambda: w._audition.editing_clip and w._audition.editing_clip["start"] == 104)
    assert w._audition.current_take()["loop"] == updated["loop"]
    assert w._audition.drag_take()["loop"] == updated["loop"]
    assert w.player._program == Program.from_clip(updated)
    w.wav.select_frames(200, 300)
    assert "loop" not in w._audition.current_take()
    assert w.player._program is None


def test_window_geometry_and_stop_on_close(editor):
    d = editor
    d.resize(974, 581)
    d.move(12, 39)
    d.play_button.click()
    QApplication.processEvents()
    size, position = d.size(), d.pos()
    assert d.audition.player.playing
    d.close()
    assert not d.w.player.playing and d.audition.player is None
    reopened = LoopMaker(d.w, d.take, d.source)
    try:
        reopened.show()
        QApplication.processEvents()
        # Qt constrains restored windows to the available desktop (offscreen can be just 800 px).
        screen = d.screen().availableGeometry()
        if screen.contains(d.frameGeometry()):
            assert reopened.size() == size and reopened.pos() == position
        elif screen.height() > size.height() + 100:
            assert reopened.height() == size.height() and reopened.y() == position.y()
        assert not d.w.player.playing
    finally:
        reopened.reject()


def test_loop_wave_trim_move_units_and_restore(editor):
    d = editor
    wave = d.wave
    assert any(label.text() == "Cross Fade" for label in d.edit_bar.findChildren(QLabel))
    assert d.fade.text() == "150 ms" and d.current.fade == 7200
    assert d.start.geometry().center().y() == d.fade.geometry().center().y()
    assert abs(d.target.value() - d.current.frames / d.play_rate) < 1e-6
    assert d.view.isVisible() and d.table.isVisible() and d.table.rowCount() == 1
    assert wave.timeline.selection == (d.lo, d.hi)
    until(lambda: wave.detail is not None or wave.n_bins >= wave.width())
    if root := os.getenv("SE_LOOP_PREVIEW"):
        d.grab().save(os.path.join(root, "default-loop.png"))
    manual = d.current

    def drag(x, offset):
        point = QPoint(x, wave.height() // 2)
        end = point + QPoint(offset, 0)
        QTest.mousePress(wave, Qt.LeftButton, pos=point)
        QTest.mouseMove(wave, end)
        QTest.mouseRelease(wave, Qt.LeftButton, pos=end)
        assert wave.timeline.selection == (d.current.start, d.current.end)

    drag(wave.timeline.pixel(d.lo, wave.width()), 86)
    assert d.current.start > d.lo and d.current.end == d.hi
    drag(wave.timeline.pixel(d.hi, wave.width()), -100)
    size = d.current.frames
    assert d.current.end < d.hi
    drag(wave.width() // 2, 500)
    assert d.current.frames == size and d.current.end == d.hi
    assert len(d.history) == 3
    d.fit_loop.click()
    d.fit_all.click()
    assert wave.timeline.span == wave.timeline.frames
    for _ in range(3):
        d.undo.click()
    assert d.current == manual
    d.start.setFocus()
    d.start.selectAll()
    QTest.keyClicks(d.start, "0.12502")
    QTest.keyClick(d.start, Qt.Key_Return)
    assert d.start.text() == "0.1 s" and d.current.start == 6001
    assert all(not d.curve.itemIcon(i).isNull() for i in range(len(CURVES)))
    assert len({d.curve.itemIcon(i).cacheKey() for i in range(len(CURVES))}) == 3
    before = d.current, d.target.value()
    for control in (d.start, d.end, d.fade, d.target):
        control.setFocus()
        QApplication.processEvents()
        assert re.fullmatch(r"\d+ ms" if control is d.fade else r"\d+\.\d s", control.text())
    d.wave.setFocus()
    QApplication.processEvents()
    assert (d.current, d.target.value()) == before
    assert d.wave.ruler_label(6001, RATE, False) == "00:00.1"
    assert d.w.wav.timeline.selection == (100, 125160)


def test_fade_wheel_and_seam_format_keep_source_precision(editor):
    d = editor

    def wheel(delta, modifiers=Qt.NoModifier):
        point = QPointF(d.fade.rect().center())
        event = QWheelEvent(point, point, QPoint(), QPoint(0, delta), Qt.NoButton, modifiers, Qt.NoScrollPhase, False)
        QApplication.sendEvent(d.fade, event)

    assert [d.zoom.itemText(i) for i in range(d.zoom.count())] == [
        "± 250 µs", "± 1 ms", "± 5 ms", "± 10 ms", "± 25 ms",
        "± 50 ms", "± 100 ms", "± 250 ms", "± 500 ms",
    ]
    assert d.zoom.itemData(0) == .25 and d.zoom.currentData() == 25
    d.fade.setValue(300)
    assert d.fade.text() == "300 ms"
    wheel(120)
    assert d.current.fade == 310 * 48
    wheel(-120, Qt.ShiftModifier)
    assert d.current.fade == 309 * 48
    wheel(240, Qt.ShiftModifier)
    assert d.current.fade == 311 * 48
    wheel(-60)
    wheel(-60)
    assert d.current.fade == 301 * 48
    d.fade.setFocus()
    d.fade.setValue(937 * 1000 / RATE)
    assert d.current.fade == 937 and d.fade.text() == "20 ms"
    d.start.setFocus()
    QApplication.processEvents()
    d.start.stepUp()
    assert d.current.fade == 937
    wheel(120, Qt.ShiftModifier)
    assert d.current.fade == 937 + 48


def test_redo_restores_loop_edits_and_new_branch(editor):
    d = editor
    assert not d.undo.isEnabled() and not d.redo.isEnabled()
    assert all(not button.text() and not button.icon().isNull() for button in (d.undo, d.redo))
    d.target.setValue(.4)
    manual = d.snapshot()
    d.search.click()
    d.table.setCurrentCell(2, 1)
    d.table.item(1, 0).setCheckState(Qt.Unchecked)
    group = d.snapshot()
    d.use_button.click()
    single = d.snapshot()
    d.undo.click()
    assert d.snapshot() == group and d.redo.isEnabled()
    d.activateWindow()
    until(d.isActiveWindow)
    d.table.setFocus()
    QTest.keyClick(d.table, Qt.Key_Z, Qt.ControlModifier)
    assert d.snapshot() == manual and not d.undo.isEnabled()
    QTest.keyClick(d.table, Qt.Key_Y, Qt.ControlModifier)
    assert d.snapshot() == group and d.table.currentRow() == 2
    assert d.table.item(1, 0).checkState() == Qt.Unchecked
    d.redo.click()
    assert d.snapshot() == single and not d.redo.isEnabled()
    d.undo.click()
    QTest.keyClick(d.table, Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier)
    assert d.snapshot() == single
    d.undo.click()
    d.fade.setValue(20)
    assert not d.redo.isEnabled() and len(d.loops) == len(group[0])
    d.undo.click()
    assert d.snapshot() == group


def has_fade_ink(image, x, y):
    # Allow for antialiasing and fractional scaling at the expected point.
    scale = image.devicePixelRatio()
    px, py = round(x * scale), round(y * scale)
    target = QColor(theme.WAVE_CROSSFADE).getRgb()[:3]
    for i in range(px - 2, px + 3):
        for j in range(py - 2, py + 3):
            rgb = image.pixelColor(i, j).getRgb()[:3]
            if max(abs(a - b) for a, b in zip(rgb, target)) < 40:
                return True
    return False


def test_loop_crossfades_follow_curve_and_viewport(editor):
    d, wave = editor, editor.wave
    d.start.setValue(RATE // 2)
    d.end.setValue(2 * RATE)
    d.fade.setValue(125)
    wave.fit_all()
    until(lambda: wave.detail is not None or wave.n_bins >= wave.width())
    loop = d.current
    top, height = wave.ruler_height + 1, wave.plot_height - 2
    for curve, quarter, crossing in (("Linear", .25, .5), ("S-curve", .15625, .5),
                                     ("Equal power", np.sin(np.pi / 8), np.sqrt(.5))):
        d.curve.setCurrentText(curve)
        image = wave.grab().toImage()
        for start in (loop.start, loop.end - loop.fade):
            left, right = (wave.timeline.pixel(f, wave.width()) for f in (start, start + loop.fade))
            assert has_fade_ink(image, (left + right) / 2, top + height * (1 - crossing))
            assert has_fade_ink(image, left + (right - left) / 4, top + height * (1 - quarter))
            assert has_fade_ink(image, right - (right - left) / 4, top + height * (1 - quarter))
    if root := os.getenv("SE_LOOP_PREVIEW"):
        wave.grab().save(os.path.join(root, "loop-crossfade.png"))

    # Only the last half of the head fade is visible. Its intersection stays at the viewport edge.
    wave.timeline.view(loop.start + loop.fade // 2, loop.fade)
    wave._view_changed()
    x, y = wave.width() / 4, top + height * (1 - np.sin(np.pi / 8))
    assert has_fade_ink(wave.grab().toImage(), x, y)
    wave.fit_all()
    d.fade.setValue(0)
    x = wave.timeline.pixel(loop.start + loop.fade // 2, wave.width())
    assert not has_fade_ink(wave.grab().toImage(), x, top + height * (1 - np.sqrt(.5)))


@pytest.mark.parametrize("reverse", [False, True])
def test_seam_draws_fade_on_playback_side(editor, reverse):
    d = editor
    d.take["reverse"] = d.wave.reverse = reverse
    d.zoom.setCurrentIndex(d.zoom.findData(250))
    d.curve.setCurrentText("Equal power")
    until(lambda: d.view.data is not None)
    samples = d.view.data[0]
    assert samples.shape == (24000, 2)
    np.testing.assert_array_equal(samples[:, 0], -samples[:, 1])
    image = d.view.grab().toImage()
    center = d.view.width() / 2
    offset = center * d.current.fade / len(d.view.data[0])
    y = 1 + (d.view.height() - 2) * (1 - np.sqrt(.5))
    assert has_fade_ink(image, center - offset, y) == (not reverse)
    assert has_fade_ink(image, center + offset, y) == reverse


def click_frame(wave, frame, *, ruler=False):
    point = QPoint(wave.timeline.pixel(frame, wave.width()), wave.ruler_height // 2 if ruler else wave.height() // 2)
    QTest.mouseClick(wave, Qt.LeftButton, pos=point)
    return max(wave.loop.origin, min(wave.timeline.frame(point.x(), wave.width()), wave.loop.end - 1))


@pytest.mark.parametrize("reverse", [False, True])
def test_loop_playhead_seek_stop_replay_and_inspect(editor, reverse):
    d = editor
    d.take["reverse"] = d.wave.reverse = reverse
    d.play_button.click()
    p, loop = d.audition.player, d.current
    assert p.playing and p.frames == loop.frames
    assert p.current_frame == (loop.frames - 1 if reverse else 0)
    assert round(d.wave._pos * d.take["frames"]) == (loop.end - 1 if reverse else loop.origin)
    program = p._program
    frame = click_frame(d.wave, loop.end - 430)
    assert p.playing and p.current_frame == frame - loop.origin
    assert round(d.wave._pos * d.take["frames"]) == frame
    assert p._program is program and program.loops == (loop,)
    assert not d.history and d.current == loop and d.view.isVisible()
    point = QPointF(d.view.rect().center())
    for delta, radius in [(120, 10), (-120, 25)]:
        event = QWheelEvent(point, point, QPoint(), QPoint(0, delta), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        QApplication.sendEvent(d.view, event)
        assert d.zoom.currentData() == radius
        until(lambda: d.view.data is not None and len(d.view.data[0]) == 2 * radius * RATE // 1000)
        assert p._program is program and p.playing
    p._frame = 0 if reverse else loop.frames - 1
    d.audition.tick(0)
    d.stop_button.click()
    assert not d.wave._is_playing and not p.playing and "Stopped" not in d.message.text()
    assert round(d.wave._pos * d.take["frames"]) == frame
    d.wave.setFocus()
    QTest.keyClick(d.wave, Qt.Key_Space)
    assert p.playing and p.frames == loop.frames and p.current_frame == frame - loop.origin
    QTest.keyClick(d.wave, Qt.Key_Space)
    assert not p.playing


def test_placing_cursor_on_zoomed_ruler_does_not_trim_or_reset_zoom(editor):
    d, wave = editor, editor.wave
    loop = d.current
    wave.timeline.view(loop.end - 900, 1200)
    wave._view_changed()
    view = wave.timeline.start, wave.timeline.span
    initial = QPoint(wave.width() // 3, wave.ruler_height // 2)
    end = QPoint(wave.timeline.pixel(loop.end, wave.width()) - 3, initial.y())
    QTest.mousePress(wave, Qt.LeftButton, pos=initial)
    QTest.mouseMove(wave, end)
    QTest.mouseRelease(wave, Qt.LeftButton, pos=end)
    cue = wave.timeline.frame(end.x(), wave.width())
    assert wave.cue == cue == round(wave._pos * d.take["frames"])
    assert not d.audition.player and not d.history and d.current == loop
    QTest.keyClick(wave, Qt.Key_Space)
    p = d.audition.player
    assert p.playing and p.current_frame == cue - loop.origin
    assert (wave.timeline.start, wave.timeline.span) == view
    click_frame(wave, loop.end)
    assert p.current_frame == loop.frames - 1 and not d.history
    QTest.keyClick(wave, Qt.Key_Space)
    assert not p.playing and wave.timeline.selection == (loop.start, loop.end)


def test_reverse_seek_to_first_rendered_sample_plays_it_before_wrap(editor):
    d = editor
    d.w.player.options = Monitor()
    d.w.player.vol = 1
    d.take["reverse"] = d.wave.reverse = True
    loop = d.current
    with sf.SoundFile(d.take["path"]) as source:
        expected = np.concatenate((loop.read(source, 0, 1), loop.read(source, loop.frames - 63, 63)[::-1]))
    for first in (True, False):
        assert click_frame(d.wave, loop.start + 100) == loop.origin
        if first:
            d.play_button.click()
        p = d.audition.player
        until(lambda: p._ring_frames >= len(expected))
        assert p.current_frame == 0
        out = np.empty_like(expected)
        p._callback(out, len(out), None, None)
        np.testing.assert_array_equal(out, expected)
        d.audition.tick(0)
        assert round(d.wave._pos * d.take["frames"]) == loop.end - 64


@pytest.mark.parametrize("reverse", [False, True])
def test_sequential_playback_seeks_within_each_full_candidate(editor, reverse):
    d = editor
    d.w.player.options = Monitor()
    d.w.player.vol = 1
    d.take["reverse"] = d.wave.reverse = reverse
    a, b = Loop(2000, 16000, 480, bridge=2000), Loop(30000, 53333, 480, bridge=2000)
    d.commit([a, b], reset=True, manual=d.current)
    assert d.view.isVisible() and d.play_mode.isEnabled()
    cue = click_frame(d.wave, a.origin + 400 if reverse else a.end - 400)
    d.play_button.click()
    p = d.audition.player
    assert p.frames == a.frames + b.frames
    assert p.current_frame == (b.frames if reverse else 0) + cue - a.origin
    with sf.SoundFile(d.take["path"]) as source:
        left, right = (loop.read(source, 0, loop.frames) for loop in (a, b))
    if reverse:
        left, right = left[::-1], right[::-1]
    offset = a.end - 1 - cue if reverse else cue - a.origin
    expected = np.concatenate((left[offset:], right[:50]))
    out = np.empty_like(expected)
    until(lambda: p._ring_frames >= len(out))
    p._callback(out, len(out), None, None)
    np.testing.assert_array_equal(out, expected)
    d.audition.tick(0)
    assert d.active_slot == d.index == 1 and d.wave.loop == b and d.kept == {0, 1}
    assert round(d.wave._pos * d.take["frames"]) == (b.end - 51 if reverse else b.origin + 50)
    frame = click_frame(d.wave, b.end - 1600, ruler=True)
    assert p.playing and p.current_frame == (0 if reverse else a.frames) + frame - b.origin
    assert d.loops == [a, b] and len(d.history) == 1
    d.stop_button.click()
    assert d.current == b and d.next_row() == 1
    d.table.setCurrentCell(0, 1)
    assert d.wave.cue is None and d.wave.loop == a


@pytest.mark.parametrize("reverse", [False, True])
def test_random_rounds_keep_audio_playhead_and_join_in_sync(editor, monkeypatch, reverse):
    d = editor
    d.w.player.options = Monitor()
    d.w.player.vol = 1
    d.take["reverse"] = d.wave.reverse = reverse
    monkeypatch.setattr("soundexplorer_ui.loop_maker.random", random.Random(15))
    loops = [Loop(start, start + frames + 120, 120, "Equal power", 2000)
             for start, frames in [(2000, 1000), (30200, 1200), (67200, 1500), (88000, 850)]]
    d.commit(loops, reset=True, manual=d.current)
    d.table.item(3, 0).setCheckState(Qt.Unchecked)
    d.table.setCurrentCell(1, 1)
    d.play_mode.setCurrentIndex(1)
    d.play_button.click()
    p = d.audition.player
    step = -1 if reverse else 1
    orders = [d.audition.row_order(d.audition.number + i * step) for i in range(5)]
    assert orders[0][0] == 1 and all(sorted(order) == [0, 1, 2] for order in orders)
    assert len({tuple(order) for order in orders}) > 1
    assert any(a[-1] == b[0] for a, b in zip(orders, orders[1:]))
    with sf.SoundFile(d.take["path"]) as source:
        samples = [loop.read(source, 0, loop.frames)[::step] for loop in loops]
    sequence = [row for order in orders for row in order]
    until(lambda: p._ring_frames >= 4 * p._program.round_frames)
    for i, row in enumerate(sequence[:-1]):
        assert d.play_order == orders[i // 3] and d.index == row and d.next_row() == sequence[i + 1]
        assert round(d.wave._pos * d.take["frames"]) == (loops[row].end - 1 if reverse else loops[row].origin)
        block = np.empty_like(samples[row])
        p._callback(block, len(block), None, None)
        np.testing.assert_array_equal(block, samples[row])
        d.audition.tick(0)
    loop = d.current
    d.audition.seek(loop.origin + 271)
    assert d.current == loop and round(d.wave._pos * d.take["frames"]) == loop.origin + 271
    until(lambda: p._ring_frames >= 100)
    out = np.empty((100, 2), np.float32)
    p._callback(out, 100, None, None)
    start = loop.frames - 272 if reverse else 271
    np.testing.assert_array_equal(out, samples[d.index][start:start + 100])


def test_seam_displays_every_source_channel(editor, tmp_path):
    take, _ = fixture_audio(tmp_path / "surround.wav", 6)
    d = LoopMaker(editor.w, take, version(take))
    try:
        d.show()
        d.zoom.setCurrentIndex(0)
        until(lambda: d.view.data is not None)
        with sf.SoundFile(take["path"]) as source:
            tail = d.current.read(source, d.current.frames - 12, 12)
            head = d.current.read(source, 0, 12)
        np.testing.assert_array_equal(d.view.data[0], np.concatenate([tail, head]))
        if root := os.getenv("SE_LOOP_PREVIEW"):
            d.grab().save(os.path.join(root, "loop-surround.png"))
    finally:
        d.reject()


def test_alternatives_use_restore_compare_and_playlist(editor):
    d = editor
    manual = d.current
    d.auto_length.click()
    assert d.target.isEnabled() and not d.exact.isEnabled()
    d.search.click()
    assert len(d.loops) > 1 and d.manual == manual
    assert d.table.isVisible() and d.kept == set(range(len(d.loops)))
    assert all(loop.start >= d.lo and loop.end <= d.hi for loop in d.loops)
    assert ":" in d.table.item(0, 1).text()
    # Closing the search progress dialog leaves the offscreen Qt platform with no active window.
    d.activateWindow()
    until(d.isActiveWindow)
    point = d.table.visualItemRect(d.table.item(1, 2)).center()
    QTest.mouseClick(d.table.viewport(), Qt.LeftButton, pos=point)
    assert d.index == 1 and not d.audition.player
    selected = d.current
    assert d.wave.timeline.selection == (selected.start, selected.end)
    assert d.kept == set(range(len(d.loops))) and Loop.from_clip(d.batch()[1]) == selected
    assert re.fullmatch(r"\d+:\d+\.\d", d.table.item(1, 1).text())
    assert re.fullmatch(r"\d+\.\d s", d.table.item(1, 3).text())
    assert all(loop.bridge == d.loops[0].start for loop in d.loops)
    d.table.setFocus()
    QTest.keyClick(d.table, Qt.Key_Space)
    p = d.audition.player
    assert p.playing and p.frames == sum(loop.frames for loop in d.loops)
    assert d.play_order == [*range(1, len(d.loops)), 0]
    p._frame = selected.frames
    d.audition.tick(0)
    assert d.active_slot == 1 and d.wave.loop == d.loops[2]
    assert d.table.currentRow() == d.index == 2
    QTest.keyClick(d.table, Qt.Key_Space)
    assert not p.playing and d.kept == set(range(len(d.loops)))
    d.table.setCurrentCell(1, 1)
    d.table.item(1, 0).setCheckState(Qt.Unchecked)
    QTest.keyClick(d.table, Qt.Key_Space)
    assert p.playing and d.play_order == [1] and p.frames == selected.frames and 1 not in d.kept
    QTest.keyClick(d.table, Qt.Key_Space)
    d.use_button.click()
    assert d.loops == [selected] and d.table.isVisible() and d.table.rowCount() == 1
    assert Loop.from_clip(d.batch()[0]) == selected
    d.undo.click()
    assert d.current == selected and d.manual == manual
    d.restore_button.click()
    assert d.current == manual and d.manual is None
    d.undo.click()
    assert d.current == selected


def test_match_checked_durations_includes_speed_and_fade(editor):
    take = dict(editor.take, speed=1.25)
    d = LoopMaker(editor.w, take, editor.source)
    try:
        d.show()
        d.amount.setValue(4)
        d.auto_length.setChecked(True)
        d.fade.setValue(70)
        d.search.click()
        assert len(d.loops) == 4
        d.table.item(2, 0).setCheckState(Qt.Unchecked)
        original = d.loops.copy()
        d.target.setValue(.4)
        d.match.click()
        assert d.loops[2] == original[2] and d.summary.text() == "Output 0.4 s"
        for row in d.kept:
            loop = d.loops[row]
            assert loop.frames == 24000 and loop.end - loop.start == 24000 + 3360
            assert loop.bridge == original[0].start
            assert d.table.item(row, 3).text() == "0.4 s"
        aligned = d.loops.copy()
        d.target.setValue(.01)
        d.match.click()
        assert d.loops == aligned
        d.undo.click()
        assert d.loops == original and d.kept == {0, 1, 3}
        for row in d.kept.copy():
            d.table.item(row, 0).setCheckState(Qt.Unchecked)
        assert not d.match.isEnabled()
    finally:
        d.reject()


def test_short_interchangeable_search_and_single_no_fade(editor):
    d = editor
    d.target.setValue(.2)
    d.fade.setValue(100)
    d.exact.setChecked(False)
    d.search.click()
    assert len(d.loops) > 1
    assert all(loop.frames >= 2 * loop.fade and loop.bridge == d.loops[0].start for loop in d.loops)
    d.restore_button.click()
    d.fade.setValue(0)
    d.search.click()
    assert "crossfade" in d.message.toolTip() and d.manual is None
    d.amount.setValue(1)
    d.search.click()
    assert d.manual and d.current.fade == 0 and d.current.bridge is None


def test_saved_names_preview_all_suffixes_and_cancel(editor):
    d = editor
    d.amount.setValue(4)
    d.target.setValue(.33)
    d.search.click()
    assert len(d.loops) == 4
    assert name_clips(d, cancel=True)[2] == [f"Field recording Loop_0{i}" for i in range(1, 5)]
    assert not list(d.w.studio.picks())
    dialog = ClipNameDialog(d, "Default", 32)
    try:
        dialog.name.setText("风 <a> &  B")
        labels = dialog.preview.toPlainText().splitlines()
        assert len(labels) == 32 and labels[0] == "风 <a> &  B_01" and labels[-1] == "风 <a> &  B_32"
        cursor = dialog.preview.textCursor()
        cursor.setPosition(len(labels[0]))
        assert cursor.charFormat().foreground().color() == QColor(theme.colors.disabled)
        assert dialog.preview.isReadOnly()
    finally:
        dialog.deleteLater()


@pytest.mark.parametrize("count", [1, 4])
def test_daw_actions_deliver_all_candidates_in_one_batch(editor, monkeypatch, tmp_path, count):
    d = editor
    if count > 1:
        d.amount.setValue(count)
        d.target.setValue(.4)
        d.search.click()
        d.table.setCurrentCell(2, 1)
        for i in range(count):
            d.table.item(i, 0).setCheckState(Qt.Unchecked)
        assert not d.kept and not d.save_button.isEnabled()
    assert len(d.loops) == count
    d.take = dict(d.take, gain=-6, reverse=True)
    d.w.wav._transfer_dir = str(tmp_path / "daw")
    sender = Mock(side_effect=lambda w, batch, parent: batch)
    monkeypatch.setattr("soundexplorer_ui.loop_maker.reaper_dialog", sender)
    d.send_button.click()
    sender.assert_called_once()
    batch = sender.call_args.args[1]
    assert sender.call_args.kwargs["parent"] is d
    assert [Loop.from_clip(take) for take in batch] == d.loops
    assert all(take["gain"] == -6 and take["reverse"] for take in batch)
    drag = Mock()
    drag.exec.return_value = Qt.CopyAction
    monkeypatch.setattr("soundexplorer_ui.spotting.QDrag", lambda source: drag)
    button = d.drag_button
    QTest.mouseClick(button, Qt.LeftButton)
    point = button.rect().center()
    QTest.mousePress(button, Qt.LeftButton, pos=point)
    QTest.mouseMove(button, point + QPoint(1, 0))
    drag.exec.assert_not_called()
    end = point + QPoint(2 * QApplication.startDragDistance(), 0)
    QTest.mouseMove(button, end)
    QTest.mouseRelease(button, Qt.LeftButton, pos=end)
    drag.exec.assert_called_once_with(Qt.CopyAction)
    files = [Path(url.toLocalFile()) for url in drag.setMimeData.call_args.args[0].urls()]
    assert [path.stem for path in files] == [clip["label"] for clip in batch]
    assert len(set(files)) == count
    with sf.SoundFile(d.take["path"]) as reader:
        for path, loop in zip(files, d.loops, strict=True):
            expected = loop.read(reader, 0, loop.frames)[::-1] * 10 ** (-6 / 20)
            np.testing.assert_allclose(sf.read(path, dtype="float32")[0], expected, atol=1e-6)
    assert not list(d.w.studio.picks())


@pytest.mark.parametrize("row, column, checked", [(0, 0, True), (4, 2, False), (2, 4, True)])
def test_drag_candidate_exports_only_pressed_loop(editor, monkeypatch, tmp_path, row, column, checked):
    d = editor
    d.target.setValue(.38)
    d.amount.setValue(5)
    d.search.click()
    assert len(d.loops) == 5
    d.take = dict(d.take, gain=-6, reverse=True)
    d.w.wav._transfer_dir = str(tmp_path / "single")
    d.table.setCurrentCell((row + 1) % 5, 1)
    if not checked:
        d.table.item(row, 0).setCheckState(Qt.Unchecked)
    kept = d.kept.copy()
    loops = d.loops.copy()
    drag = Mock()
    drag.exec.return_value = Qt.CopyAction
    factory = Mock(return_value=drag)
    monkeypatch.setattr("soundexplorer_ui.spotting.QDrag", factory)
    viewport = d.table.viewport()
    rect = d.table.visualItemRect(d.table.item(row, column))
    point = QPoint(rect.right() - 8, rect.center().y()) if column == 0 else rect.center()
    QTest.mouseClick(viewport, Qt.LeftButton, pos=point)
    assert d.index == row and d.kept == kept
    d.table.setCurrentCell((row + 1) % 5, 1)
    if checked:
        d.play()
    QTest.mousePress(viewport, Qt.LeftButton, pos=point)
    QTest.mouseMove(viewport, point + QPoint(1, 0))
    factory.assert_not_called()
    if checked:
        d.audition_row(1)
        assert d.index != row
    end = point + QPoint(0, d.table.rowHeight(row) + 4)
    QTest.mouseMove(viewport, end)
    QTest.mouseRelease(viewport, Qt.LeftButton, pos=end)
    factory.assert_called_once_with(d.table)
    drag.exec.assert_called_once_with(Qt.CopyAction)
    url, = drag.setMimeData.call_args.args[0].urls()
    path = Path(url.toLocalFile())
    assert path.stem == f"{d.default_name}_{row + 1:02}"
    assert list(path.parent.glob("*.wav")) == [path]
    assert sf.info(path).subtype == "FLOAT"
    with sf.SoundFile(d.take["path"]) as reader:
        loop = loops[row]
        expected = loop.read(reader, 0, loop.frames)[::-1] * 10 ** (-6 / 20)
        np.testing.assert_allclose(sf.read(path, dtype="float32")[0], expected, atol=1e-6)
    assert d.kept == kept and d.loops == loops and not list(d.w.studio.picks())


def test_row_drag_cancel_and_source_change(editor, tmp_path, monkeypatch):
    d = editor
    d.w.wav._transfer_dir = str(tmp_path / "cancel")
    drag = Mock()
    drag.exec.return_value = Qt.IgnoreAction
    record = Mock()
    monkeypatch.setattr("soundexplorer_ui.spotting.QDrag", lambda source: drag)
    monkeypatch.setattr(d.w.studio, "record", record)
    viewport = d.table.viewport()
    checkbox = d.table.visualItemRect(d.table.item(0, 0))
    QTest.mouseClick(viewport, Qt.LeftButton, pos=QPoint(10, checkbox.center().y()))
    assert not d.kept
    drag.exec.assert_not_called()
    before = d.snapshot()
    d.drag(0)
    drag.exec.assert_called_once_with(Qt.CopyAction)
    assert d.snapshot() == before and "Dragged" not in d.message.text()
    stamp = d.source.mtime_ns
    os.utime(d.take["path"], ns=(stamp, stamp + 2000000000))
    d.drag(0)
    assert "source changed" in d.message.text() and d.snapshot() == before
    drag.exec.assert_called_once()
    record.assert_not_called()


@pytest.mark.parametrize("theme", ["graphite", "light", "dark", "contrast", "signal"])
def test_generate_group_layout_and_export(editor, theme, tmp_path):
    d = editor
    d.w._settings["theme"] = theme
    d.w._apply_theme()
    d.amount.setValue(4)
    d.target.setValue(.37)
    d.search.click()
    assert len(d.loops) == 4
    d.table.item(3, 0).setCheckState(Qt.Unchecked)
    d.table.setCurrentCell(1, 1)
    d.start.setValue(d.current.start + 5)
    unchecked = d.loops[3]
    d.target.setValue(16000 / d.play_rate)
    d.match.click()
    assert d.loops[3] == unchecked and all(d.loops[i].frames == 16000 for i in d.kept)
    d.play_button.click()
    until(lambda: d.view.data is not None and d.audition.player._ring_frames > 0)
    order = d.play_order
    assert order == [1, 2, 0]
    assert d.audition.player.frames == 3 * 16000
    assert d.audition.player._program.loops == tuple(d.loops[i] for i in order)
    assert all(loop.fade == 7200 for loop in d.loops)
    d.stop()
    base = "Field & Metal"
    expected = [f"{base}_{i:02}" for i in (1, 2, 3)]
    _, preview, labels = name_clips(d, base)
    assert preview.splitlines() == labels == expected
    stored = list(d.w.studio.picks())
    assert [t["label"] for t in stored] == expected
    assert all(Loop.from_clip(t).frames == 16000 for t in stored)
    assert len({t["loop"]["bridge"] for t in stored}) == 1
    assert d.search.objectName() == "primary"
    for width in (1160, 854, 640, 1350):
        d.resize(width, 610)
        QApplication.processEvents()
        QApplication.processEvents()
        assert d.sidebar.geometry().right() < d.wave.geometry().left()
        for column in ((d.play_button, d.wave, d.edit_bar, d.view, d.details, d.save_button),
                       (d.count, d.target, d.exact, d.search, d.table, d.use_button)):
            for a, b in zip(column, column[1:]):
                assert a.geometry().bottom() < b.geometry().top(), (a, a.geometry(), b, b.geometry())
        assert d.summary.isVisible() and d.view.height() >= 132
        assert d.summary.width() >= d.summary.fontMetrics().horizontalAdvance(d.summary.text())
        assert d.start.geometry().center().y() == d.summary.geometry().center().y()
        if width >= 1160:
            assert d.start.geometry().center().y() == d.fade.geometry().center().y()
            assert d.summary.geometry().right() < d.fade.geometry().left()
        else:
            assert d.start.geometry().bottom() < d.fade.geometry().top()
        assert d.edit_bar.rect().contains(d.zoom.geometry())
        for field in (d.start, d.end, d.fade):
            assert field.lineEdit().width() >= field.fontMetrics().horizontalAdvance(field.text())
        for line in ((d.target, d.match), (d.exact, d.auto_length, d.amount),
                     (d.start, d.end, d.summary), (d.fade, d.curve, d.zoom),
                     (d.play_button, d.stop_button, d.play_mode, d.undo, d.redo, d.fit_loop, d.fit_all),
                     (d.send_button, d.drag_button, d.save_button)):
            for a, b in zip(line, line[1:]):
                assert a.isVisible() and b.isVisible() and a.geometry().right() < b.geometry().left(), (
                    a.accessibleName(), a.geometry(), b.accessibleName(), b.geometry())
        if root := os.getenv("SE_LOOP_PREVIEW"):
            d.grab().save(os.path.join(root, f"loop-{theme}-{width}.png"))
    form = ExportDialog(d.w, stored)
    form.load("Editing")
    options = form.options()
    assert options.eq and options.reverse and options.speed and not options.zero and not options.pre
    assert "16000 frames" in form.loop_info.text()
    form.controls["rate"].setCurrentIndex(1)
    assert "14700 frames" in form.loop_info.text()
    form.deleteLater()


@pytest.mark.parametrize("reverse", [False, True])
def test_callback_and_loop_clip_are_the_export(editor, tmp_path, reverse):
    d = editor
    w = d.w
    w.player.options = Monitor()
    w.player.vol = 1
    d.take = dict(d.take, reverse=reverse)
    d.fade.setValue(12.5)
    d.end.setValue(6310)
    loop = d.current
    cue = click_frame(d.wave, loop.origin + 1199 if reverse else loop.end - 1200)
    assert d.audition.player is None and not d.wave._is_playing
    d.play_button.click()
    p = d.audition.player
    until(lambda: p._ring_frames >= 18000)
    out = np.zeros((18000, 2), dtype="float32")
    p._callback(out, len(out), None, None)
    clip, = d.batch()
    wav = export_take(clip, tmp_path / "out", 1, ExportOptions(), lambda: False)
    audio = sf.read(wav, dtype="float32")[0]
    assert len(audio) == 5610
    offset = loop.end - 1 - cue if reverse else cue - loop.origin
    np.testing.assert_array_equal(out, np.tile(audio, (5, 1))[offset:offset + len(out)])
    name_clips(d)
    d.reject()
    w._audition.play_take(next(w.studio.picks()))
    until(lambda: w.player._program and w.player.playing)
    for i in range(0, len(out), 1024):
        block = out[i:i + 1024]
        until(lambda: w.player._ring_frames >= len(block))
        w.player._callback(block, len(block), None, None)
    np.testing.assert_array_equal(out, np.tile(audio, (4, 1))[:len(out)])


def test_menu_entry_modal_guard_and_speed(editor):
    w = editor.w
    editor.reject()
    w._stop()
    w.player.speed = .5
    results = []

    def capture():
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, LoopMaker):
            dialog.target.setValue(.65)
            dialog.exact.setChecked(True)
            dialog.find()
            results.append((dialog.lo, dialog.hi, dialog.current.frames, dialog.summary.text()))
            dialog.reject()

    def choose():
        menu = QApplication.activePopupWidget()
        if menu:
            for action in menu.actions():
                if action.text() == "Loop Maker…":
                    QTimer.singleShot(40, capture)
                    QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(action).center())
                    return
            menu.close()

    for launch, callback in ((w.bTakeMenu.click, choose),
                             (lambda: w.bLoop.customContextMenuRequested.emit(QPoint(1, 1)), choose),
                             (w.bLoopMaker.click, capture)):
        QTimer.singleShot(25, callback)
        launch()
    assert len(results) == 3
    assert all(r[:3] == (100, 125160, 15600) and r[3] == f"Output {.65:.1f} s" for r in results)
    assert not w.player.playing and w.player.speed == .5 and w.bLoop.isChecked()
    assert w.wav.timeline.selection == (100, 125160)


def test_editor_prevents_stale_save_and_new_undo(editor):
    d = editor
    d.target.setValue(.25)
    d.fade.setValue(100)
    d.find()
    assert len(d.loops) > 1
    d.undo.click()
    assert len(d.loops) == 1 and d.current.start == 100 and d.current.end == 125160
    stamp = d.source.mtime_ns
    os.utime(d.take["path"], ns=(stamp, stamp + 2000000000))
    d.save()
    assert not list(d.w.studio.picks())
    assert "source changed" in d.message.text()
    d.reject()
    assert not d.w.player.playing


def test_wave_drag_uses_the_loop_only_for_its_own_selection(tmp_path):
    take, audio = fixture_audio(tmp_path / "hits.wav")
    loop = Loop(1700, 10000, 911)
    clip = loop.clip(take, (1700, 10000), version(take))
    with sf.SoundFile(take["path"]) as reader:
        expected = loop.read(reader, 0, loop.frames)
    for start, end, samples in ((1700, 10000, expected), (12000, 12800, audio[12000:12800])):
        job = RegionTransfer(take["path"], "hits.wav", None, RATE, tmp_path / "transfer", start, end,
                             frames=len(audio), take=clip)
        job.run()
        assert not job.error and job.output
        np.testing.assert_array_equal(sf.read(job.output, dtype="float32")[0], samples)
