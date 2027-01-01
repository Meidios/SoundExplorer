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
