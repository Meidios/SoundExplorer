from __future__ import annotations

import importlib.util
import time
from pathlib import Path

import numpy as np
import soundfile as sf


class _FakeOutputStream:
    opens = 0

    def __init__(self, **kwargs):
        type(self).opens += 1
        self.samplerate = kwargs["samplerate"]
        self.channels = kwargs["channels"]
        self.active = False

    def start(self) -> None:
        self.active = True

    def stop(self) -> None:
        self.active = False

    def close(self) -> None:
        self.active = False


def test_player_reuses_output_stream_and_does_not_decode_during_load(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("SOUNDEXPLORER_DATA_HOME", str(tmp_path / "runtime"))
    monkeypatch.setenv("SOUNDEXPLORER_LEGACY_HOME", str(tmp_path / "legacy"))
    (tmp_path / "legacy").mkdir()
    source = Path(__file__).resolve().parents[1] / "soundexplorer.py"
    spec = importlib.util.spec_from_file_location("soundexplorer_streaming", source)
    assert spec and spec.loader
    soundexplorer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(soundexplorer)
    application = soundexplorer.QApplication.instance() or soundexplorer.QApplication([])
    sample_rate = 48_000
    paths = []
    signal = np.zeros((sample_rate, 1), dtype=np.float32)
    signal[:1_000, 0] = np.linspace(1.0, 0.0, 1_000, dtype=np.float32)
    for index in range(12):
        path = tmp_path / f"kick_{index:02}.wav"
        sf.write(path, signal, sample_rate, subtype="PCM_24")
        paths.append(path)

    _FakeOutputStream.opens = 0
    monkeypatch.setattr(soundexplorer.sd, "OutputStream", _FakeOutputStream)
    monkeypatch.setattr(
        soundexplorer.sd,
        "query_devices",
        lambda *args, **kwargs: {"default_samplerate": sample_rate, "max_output_channels": 2},
    )
    player = soundexplorer.Player()
    timings = []
    try:
        for path in paths:
            started = time.perf_counter()
            assert player.load(str(path))
            timings.append(time.perf_counter() - started)
        assert _FakeOutputStream.opens == 1
        assert float(np.median(timings)) < 0.02
        assert player.data is None
        player.play(0)
        deadline = time.perf_counter() + 1.0
        while player._ring_frames == 0 and time.perf_counter() < deadline:
            time.sleep(0.005)
        output = np.zeros((512, 2), dtype=np.float32)
        player._callback(output, len(output), None, None)
        assert np.max(np.abs(output)) > 0.9
        application.processEvents()
    finally:
        player.close()


def test_sequence_keeps_cached_short_take_and_resampler_history(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QApplication

    from soundexplorer_core.monitor import Monitor
    from soundexplorer_services.player import Player

    app = QApplication.instance() or QApplication([])
    source = tmp_path / "regions.wav"
    original = np.random.default_rng(230).uniform(-.4, .4, (8192, 2)).astype("float32")
    sf.write(source, original, 44100, subtype="FLOAT")
    ranges = ((0, 115), (115, 256), (256, 384), (384, 2048), (2048, 8192))

    def render(spans, *, rate=44100, block=512, speed=1., reverse=False, cache=False, length=0.):
        player = Player()
        monkeypatch.setattr(player, "_ensure_stream", lambda: True)
        player._output_sr, player._output_ch = rate, 2
        player.set_blocksize(block)
        player.speed = speed
        player.configure_monitor(Monitor(reverse=reverse, length=length))
        try:
            assert player.load(str(source), (original[:2048], 44100) if cache else None)
            player.set_range(*spans[0])
            player.set_sequence(spans)
            assert player.play(spans[0][0])
            deadline = time.monotonic() + 4
            while player._eof_generation != player._generation and time.monotonic() < deadline:
                time.sleep(.001)
            assert player._eof_generation == player._generation
            assert player.sequence_index == 0
            rendered = []
            while player.playing:
                assert time.monotonic() < deadline
                buf = np.empty((block, 2), np.float32)
                valid = min(player._ring_frames, block)
                player._callback(buf, block, None, None)
                assert not buf[valid:].any()
                rendered.append(buf[:valid])
            assert player.sequence_index == len(spans) - 1
            return np.concatenate(rendered)
        finally:
            player.close()
            app.processEvents()

    for block in (128, 256, 512, 1024):
        np.testing.assert_array_equal(render(ranges, block=block, cache=True), original)
    for rate, speed in ((48000, 1.), (96000, 1.25), (44100, .75)):
        continuous = render(((0, len(original)),), rate=rate, speed=speed)
        np.testing.assert_array_equal(render(ranges, rate=rate, speed=speed), continuous)
    reversed_takes = np.concatenate([original[a:b][::-1] for a, b in ranges])
    np.testing.assert_array_equal(render(ranges, reverse=True), reversed_takes)
    shortened = np.concatenate([original[a:min(b, a + 441)] for a, b in ranges])
    np.testing.assert_array_equal(render(ranges, length=.01), shortened)
