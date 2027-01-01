"""Cross-check library, audition and delivery against independent audio fixtures."""
from __future__ import annotations

import struct
from contextlib import closing

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core import analysis
from soundexplorer_core.monitor import match_gain
from soundexplorer_core.storage import AudioDatabase, AudioFilters
from soundexplorer_services import workers
from soundexplorer_services.delivery import _measure


def _wave(path, data, rate, mask):
    sf.write(path, data, rate, format="WAVEX", subtype="FLOAT")
    raw = bytearray(path.read_bytes())
    struct.pack_into("<I", raw, raw.index(b"fmt ") + 28, mask)
    path.write_bytes(raw)


def test_signed_true_peak_is_independent_of_channel_layout():
    rate = 48000
    t = np.arange(rate)
    tone = (np.sin(np.pi * t / 2 + np.pi / 4) * np.hanning(rate)).astype("float32")
    assert abs(tone).max() == pytest.approx(2 ** -0.5)
    expected = analysis._true_peak(tone)
    assert expected == pytest.approx(1.0, abs=0.001)
    for data in (tone[:, None], np.column_stack((tone, -tone)), np.column_stack((tone, tone * 0.1))):
        assert analysis._true_peak(data) == expected
        assert analysis.compute_features(data, rate).true_peak_db == pytest.approx(0, abs=0.01)


@pytest.mark.parametrize("channel,weight", [(0, 1.0), (2, 0.0), (3, 1.41)])
def test_wave_mask_survives_one_pass_decode_delivery_and_match(tmp_path, channel, weight):
    rate = 48000
    mask = 0x20B  # FL, FR, LFE, SL instead of the default quad layout.
    data = np.zeros((100003, 4), dtype="float32")
    data[:, channel] = 0.1 * np.sin(2 * np.pi * 1000 * np.arange(len(data)) / rate)
    path = tmp_path / "layout.wav"
    _wave(path, data, rate, mask)
    db = AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        workers.Scanner(str(path), db).run()
        workers.AnalysisCoordinator(db.path, settings={"enable_gpu_analysis": False}).run()
        row = db.get_by_path(str(path))
        assert row["analysis_state"] == "ready"
        measured = row["integrated_lufs"]
        exported = _measure(np.split(data, [7, 2033, 61523]), "LUFS", rate, 4, mask)
        with sf.SoundFile(path) as reader:
            assert analysis.wave_channel_mask(reader) == mask
            gain = match_gain(reader, 0, len(data), -18, None, None, lambda: False, mask)
            cached = match_gain(reader, 0, len(data), -18, measured, row["true_peak"], lambda: False, mask)
        if not weight:
            assert measured is exported is None
            assert gain == cached == 1.0
        else:
            assert measured == pytest.approx(-23.004 + 10 * np.log10(weight), abs=0.01)
            assert exported == pytest.approx(measured, abs=1e-8)
            assert gain == pytest.approx(cached, abs=1e-9)
        assert row["true_peak"] == pytest.approx(-20, abs=0.1)


def test_match_selection_true_peak_across_a_read_boundary(tmp_path):
    data = np.zeros((99000, 2), dtype="float32")
    data[65535:65537] = [0.98, -0.98]
    path = tmp_path / "seam.wav"
    sf.write(path, np.pad(data, ((11, 23), (0, 0))), 48000, subtype="FLOAT")
    features = analysis.compute_features(data, 48000)
    with sf.SoundFile(path) as reader:
        # Whole-file measurements must not be used for a selection.
        gain = match_gain(reader, 11, 11 + len(data), -16, -40, -30, lambda: False)
    assert features.true_peak_db > 0
    assert 20 * np.log10(gain) + features.true_peak_db == pytest.approx(-1, abs=1e-9)


def test_short_match_retains_gated_rms_and_lufs_needs_a_full_gate(tmp_path):
    path = tmp_path / "short.wav"
    data = np.zeros((12000, 1), dtype="float32")
    data[:4800] = 0.01
    sf.write(path, data, 48000, subtype="FLOAT")
    with sf.SoundFile(path) as reader:
        assert match_gain(reader, 0, len(data), -30, None, None, lambda: False) == pytest.approx(10**0.5)
    with pytest.raises(ValueError, match="400 ms"):
        _measure([data], "LUFS", 48000, 1)
    assert _measure([data], "Peak", 48000, 1) == pytest.approx(-40)


@pytest.mark.parametrize("channels,expected", [
    (4, [1, 1, 1.41, 1.41]),
    (5, [1, 1, 1, 1.41, 1.41]),
    (6, [1, 1, 1, 0, 1.41, 1.41]),
    (8, [1, 1, 1, 0, 1.41, 1.41, 1.41, 1.41]),
])
def test_unlabelled_and_invalid_layouts(channels, expected):
    np.testing.assert_array_equal(analysis.loudness_weights(channels), expected)
    np.testing.assert_array_equal(analysis.loudness_weights(channels, 1), expected)


def test_long_recordings_reserve_memory_through_computation(tmp_path, monkeypatch):
    db = AudioDatabase(str(tmp_path / "queue.db"))
    with closing(db.conn):
        db.upsert_many(
            dict(path=str(tmp_path / f"{i}.wav"), name=f"{i}.wav", fmt="WAV", bits=24, size=12345,
                 dur=600, rate=192000, ch=8, analysis_state="pending")
            for i in range(2)
        )
        monkeypatch.setattr(workers, "_memory_headroom", lambda: 32 * 1024**3)
        worker = workers.AnalysisCoordinator(db.path, settings={"enable_gpu_analysis": False})
        with closing(worker._gpu):
            rows = db.analysis_page(None, 2, 2)
            assert rows[0]["working_bytes"] == 300 * 192000 * (8 * 4 + 10)
            worker._stage_rows(rows)
            reading = {}
            first, *_ = worker._take_job(worker._pending_paths, reading)
            reading.clear()
            assert worker._take_job(worker._pending_paths, reading) is None
            worker._finish_job(first[0])
            assert worker._take_job(worker._pending_paths, reading) is not None


def test_large_prefix_uses_the_same_streaming_filter_across_render_cuts(monkeypatch):
    rate = 192000
    frames = analysis.MAX_TRANSFORM_SAMPLES // 8 + 37
    data = np.zeros((frames, 8), dtype="float32")
    data[:, 3] = 0.9
    data[:, 4] = 0.1 * np.sin(2 * np.pi * 1000 * np.arange(frames) / rate)
    data[65520:65564, 7] = -0.7
    monkeypatch.setattr(analysis, "_k_weight", lambda *args: pytest.fail("Unexpected FFT filter"))
    blocks = np.split(data, [600, 65536, 191999, 410019])
    exported = _measure(blocks, "LUFS", rate, 8, expected=frames)
    assert exported == pytest.approx(analysis.integrated_lufs(data, rate), abs=1e-10)
    data[:, 3] = 0
    assert exported == pytest.approx(analysis.integrated_lufs(data, rate), abs=1e-10)


def test_upgrade_is_bounded_and_keeps_waveforms_and_search(tmp_path, monkeypatch):
    db = AudioDatabase(str(tmp_path / "upgrade.db"))
    with closing(db.conn):
        db.upsert_many(
            dict(path=str(tmp_path / f"{i}.wav"), name=f"{i}.wav", fmt="WAV", bits=24, size=12345,
                 dur=1, rate=48000, ch=1, analysis_version=4, analysis_state="ready",
                 integrated_lufs=-20, true_peak=-5, crest_factor=12, brightness=40, waveform="[[1,-1]]")
            for i in range(259)
        )
        assert db.recover_interrupted_work()["stale"] == 256
        assert len(db.pending_analysis()) == 256
        old = db.get_by_path(str(tmp_path / "258.wav"))
        assert old["waveform_data"] == "[[1,-1]]"
        assert old["analysis_state"] == "ready"
        vector = analysis.feature_vector_from_mapping(old)
        assert vector.brightness == 40 and vector.integrated_lufs is vector.true_peak_db is vector.crest_factor_db is None
        assert len(db.search()) == 259
        assert not list(db.iter_search(filters=AudioFilters(integrated_lufs=(-30, -10))))
        features = analysis.compute_features(np.zeros((400, 1)), 48000)

        def analyze(job, preview, **kwargs):
            return workers._AnalysisResult(job, features=features)

        for remaining in (3, 0):
            worker = workers.AnalysisCoordinator(db.path, settings={"enable_gpu_analysis": False})
            monkeypatch.setattr(worker, "_analyze", analyze)
            worker.run()
            assert len(db.pending_analysis()) == remaining
        assert db.conn.execute("SELECT count(*) FROM files WHERE analysis_version=5 AND analysis_state='ready'").fetchone()[0] == 259
        assert not any(db.recover_interrupted_work().values())
