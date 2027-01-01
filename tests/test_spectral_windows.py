from contextlib import closing
from threading import Event
from unittest.mock import MagicMock

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core.analysis import DETAIL_WAVEFORM_BINS
from soundexplorer_core.spectral_windows import SpectralWindows
from soundexplorer_services import preview, workers
from soundexplorer_services.waveform_cache import WaveformStore


@pytest.mark.parametrize("block_size", [137, 2048, 65536])
def test_overlapping_edge_and_cross_block_windows_match_full_file(block_size):
    data = np.random.default_rng(8).normal(size=(75773, 2)).astype(np.float32)
    bins = 93
    windows = SpectralWindows(bins)
    for start in range(0, len(data), block_size):
        windows.feed(data[start:start + block_size], start, len(data))
    expected = workers._compute_spectral_colors(data.mean(axis=1), 48000, bins)
    assert workers._compute_spectral_colors(windows.mono(data[:1]), 48000, bins) == expected


@pytest.mark.parametrize("mode", ["colors_only", "waveform", "network"])
def test_long_spectral_preview_uses_whole_timeline_in_one_read(tmp_path, monkeypatch, mode):
    rate = 8000
    path = str(tmp_path / "ten_minutes.wav")
    data = np.zeros(600 * rate, np.float32)
    for second, frequency in [(151, 400), (451, 1000), (599, 2200)]:
        data[second * rate:(second + 1) * rate] = np.sin(2 * np.pi * frequency * np.arange(rate) / rate)
    sf.write(path, data, rate, subtype="FLOAT")
    settings = dict(enable_spectral_colors=True, enable_region_detection=False, enable_gpu_analysis=False)
    colors = []
    reads = MagicMock(wraps=sf.SoundFile)
    if mode == "network":
        db = workers.AudioDatabase(str(tmp_path / "catalog.db"))
        with closing(db.conn):
            workers.Scanner(path, db).run()
            monkeypatch.setattr(workers, "is_network_path", lambda _: True)
            worker = workers.AnalysisCoordinator(db.path, settings=settings)
            worker.prioritize([path])
            original = workers.compute_features_v2
            lengths = []

            def features(prefix, sr, **kwargs):
                lengths.append(len(prefix))
                return original(prefix[:1024], sr)

            monkeypatch.setattr(workers, "compute_features_v2", features)
            monkeypatch.setattr(sf, "SoundFile", reads)
            worker.colorsReady.connect(lambda _, values: colors.extend(values))
            worker.run()
            assert lengths == [300 * rate]
            bins = DETAIL_WAVEFORM_BINS
    else:
        bins = 600
        worker = workers.WaveformWorker(path, bins, settings, need_waveform=mode == "waveform")
        monkeypatch.setattr(sf, "SoundFile", reads)
        worker.colorsReady.connect(lambda _, values: colors.extend(values))
        worker.run()
        assert [i for i, color in enumerate(colors) if color != (60, 60, 60)] == [151, 451, 599]
    reads.assert_called_once_with(path)
    assert colors == workers._compute_spectral_colors(data, rate, bins)


def test_only_old_long_file_colors_are_invalidated(tmp_path, monkeypatch):
    path = str(tmp_path / "long.wav")
    sf.write(path, np.zeros(301 * 8000, np.float32), 8000)
    db = workers.AudioDatabase(str(tmp_path / "catalog.db"))
    controller = MagicMock()
    controller._waveform.get.return_value = None
    monkeypatch.setattr(preview, "read_artwork", lambda _: None)
    with closing(db.conn):
        for valid in (False, True):
            cached = {"regions": [[0.2, 0.4]], "colors": [[60, 60, 60]]}
            if valid:
                cached["full_length_colors"] = True
            controller._analysis.get.return_value = cached
            preview.PreviewController._prepare(controller, 1, Event(), path, db.path, "", {}, 0)
            result = controller._post_ready.call_args.args[1]
            assert result.analysis["regions"] == cached["regions"]
            assert ("colors" in result.analysis) == valid


def test_queued_analysis_cannot_be_saved_under_a_new_file_version(tmp_path):
    path = tmp_path / "replaced.wav"
    path.write_bytes(b"v1")
    st = path.stat()
    source = (st.st_size, st.st_mtime_ns)
    store = WaveformStore(tmp_path / "cache")
    gate = Event()
    with closing(store):
        store._pool.submit(gate.wait, 5)
        try:
            store.save_analysis(path, "sig", {"colors": [[1, 2, 3]], "_source": source})
            store.save_waveform(path, "sig", "detail", np.ones((1, 4, 2)), source=source)
            path.write_bytes(b"version 2")
        finally:
            gate.set()
        store._pool.submit(lambda: None).result(timeout=5)
        assert not list(store.analysis.directory.glob("*.json"))
        assert not list(store.waveforms.directory.glob("*.npy"))
