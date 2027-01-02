from __future__ import annotations

import math
import os
import threading
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core.analysis import (
    DETAIL_WAVEFORM_BINS,
    LIST_WAVEFORM_BINS,
    MAIN_FAST_WAVEFORM_BINS,
    WAVEFORM_CACHE_VERSION,
    compute_features,
    downsample_multichannel_envelope,
    quick_audio_summary,
    robust_statistics,
    similarity_distance,
)
from soundexplorer_core.cache import AnalysisCache, WaveformCache, analysis_cache_key, indexed_cache_key
from soundexplorer_services import preview, workers
from soundexplorer_services.waveform_cache import WaveformStore


def test_cancelled_stereo_and_silent_features():
    rate = 48000
    tone = (0.4 * np.sin(2 * np.pi * 440 * np.arange(rate) / rate)).astype(np.float32)
    same = compute_features(np.column_stack((tone, tone)), rate)
    opposite = compute_features(np.column_stack((tone, -tone)), rate)
    assert opposite.rms_db == pytest.approx(same.rms_db)
    assert opposite.brightness == pytest.approx(same.brightness)
    assert opposite.crest_factor_db == pytest.approx(3.01, abs=0.01)
    silent = compute_features(np.zeros((rate, 2)), rate)
    assert silent.crest_factor_db is None and silent.brightness is None


@pytest.mark.parametrize("rate", (44100, 48000, 96000))
def test_analyzer_accepts_clicks_and_abstains_on_single_pitches(rate):
    from soundexplorer_ui.analyzer import AnalyzerDialog as analyzer
    from soundexplorer_ui.i18n import tr

    t = np.arange(3 * rate) / rate
    tone = np.sin(2 * np.pi * 440 * t)
    for data in (t * 0, tone, np.sin(2 * np.pi * 55 * t), np.random.default_rng(42).normal(size=t.size)):
        assert analyzer._detect_key(data, rate) == tr("Unavailable")
    assert analyzer._detect_bpm(tone, rate) is None
    chord = sum(np.sin(2 * np.pi * f * t) for f in (261.63, 329.63, 392.0))
    assert analyzer._detect_key(chord, rate) == tr("{0} Major", "C")
    for bpm in (60, 120, 128, 150, 180):
        clicks = np.zeros(rate * 6)
        clicks[np.rint(np.arange(0.1, 5.99, 60 / bpm) * rate).astype(int)] = 0.75
        assert analyzer._detect_bpm(clicks, rate) == pytest.approx(bpm, rel=0.02)


def test_features_cover_silence_short_audio_and_similarity() -> None:
    sample_rate = 48_000
    time = np.arange(sample_rate, dtype=np.float64) / sample_rate
    tone = (0.1 * np.sin(2 * np.pi * 440 * time)).astype(np.float32)
    left = compute_features(tone, sample_rate)
    right = compute_features(tone * 0.9, sample_rate)
    short = compute_features(np.zeros(100, dtype=np.float32), sample_rate)
    assert left.integrated_lufs is not None
    assert short.integrated_lufs is None
    stats = robust_statistics([left, right])
    assert similarity_distance(left, left, stats) == 0
    assert math.isfinite(similarity_distance(left, right, stats))


def test_cache_is_lazy_and_invalidates_on_file_change(tmp_path: Path) -> None:
    source = tmp_path / "audio.wav"
    source.write_bytes(b"first")
    key = analysis_cache_key(source, 2, "regions:a")
    cache = AnalysisCache(tmp_path / "cache", max_items=2, max_bytes=1_024)
    cache.put(key, {"regions": [[0, 1]]})
    fresh = AnalysisCache(tmp_path / "cache", max_items=2, max_bytes=1_024)
    assert not fresh._memory
    assert fresh.get(key) == {"regions": [[0, 1]]}
    source.write_bytes(b"changed-size")
    assert analysis_cache_key(source, 2, "regions:a") != key


def test_quick_audio_summary_reads_head_and_bounded_waveform(tmp_path: Path) -> None:
    sample_rate = 48_000
    source = tmp_path / "preview.wav"
    signal = np.linspace(-1.0, 1.0, sample_rate * 12, dtype=np.float32)
    sf.write(source, signal, sample_rate, subtype="FLOAT")

    summary = quick_audio_summary(source, exact_seconds=10, head_seconds=0.25)

    assert summary.frames == len(signal)
    assert summary.duration == 12.0
    assert summary.head.shape == (12_000, 1)
    assert len(summary.waveform) == LIST_WAVEFORM_BINS
    assert max(upper for upper, _lower in summary.waveform) == 1.0
    assert min(lower for _upper, lower in summary.waveform) == -1.0
    assert summary.fast_waveform is None
    assert summary.detail_waveform is None


def test_quick_audio_summary_can_skip_all_waveform_reads(tmp_path: Path) -> None:
    sample_rate = 48_000
    source = tmp_path / "network-preview.wav"
    signal = np.linspace(-1.0, 1.0, sample_rate * 2, dtype=np.float32)
    sf.write(source, signal, sample_rate, subtype="FLOAT")

    summary = quick_audio_summary(source, bins=0, fast_bins=0, detail_bins=0, head_seconds=0.25)

    assert summary.head.shape == (12_000, 1)
    assert summary.waveform == ()
    assert summary.fast_waveform is None
    assert summary.detail_waveform is None


def test_short_waveform_preserves_each_signed_channel(tmp_path: Path) -> None:
    sample_rate = 48_000
    source = tmp_path / "stereo.wav"
    left = np.linspace(0.1, 0.8, sample_rate, dtype=np.float32)
    right = np.linspace(-0.9, -0.2, sample_rate, dtype=np.float32)
    signal = np.column_stack((left, right))
    sf.write(source, signal, sample_rate, subtype="FLOAT")

    summary = quick_audio_summary(source, detail_bins=DETAIL_WAVEFORM_BINS)

    assert len(summary.waveform) == LIST_WAVEFORM_BINS
    assert summary.fast_waveform is None
    assert summary.detail_waveform is not None
    assert len(summary.detail_waveform) == 2
    assert all(len(channel) == DETAIL_WAVEFORM_BINS for channel in summary.detail_waveform)
    assert all(lower >= 0 for _upper, lower in summary.detail_waveform[0])
    assert all(upper <= 0 for upper, _lower in summary.detail_waveform[1])


def test_short_summary_builds_fast_multichannel_layer_without_detail(tmp_path: Path) -> None:
    sample_rate = 48_000
    source = tmp_path / "fast-stereo.wav"
    signal = np.column_stack(
        (
            np.linspace(-1.0, 0.5, sample_rate, dtype=np.float32),
            np.linspace(0.75, -0.25, sample_rate, dtype=np.float32),
        )
    )
    sf.write(source, signal, sample_rate, subtype="FLOAT")

    summary = quick_audio_summary(source)

    assert summary.fast_waveform is not None
    assert len(summary.fast_waveform) == 2
    assert all(len(channel) == MAIN_FAST_WAVEFORM_BINS for channel in summary.fast_waveform)


def test_downsampled_envelope_keeps_transient_peak() -> None:
    channel = [(0.0, 0.0)] * 99 + [(1.0, -0.5)] + [(0.0, 0.0)] * 100
    reduced = downsample_multichannel_envelope((tuple(channel),), 20)

    assert len(reduced[0]) == 20
    assert max(upper for upper, _lower in reduced[0]) == 1.0
    assert min(lower for _upper, lower in reduced[0]) == -0.5


def test_binary_waveform_cache_round_trip(tmp_path: Path) -> None:
    cache = WaveformCache(tmp_path / "waveforms", max_items=4, max_bytes=1024 * 1024)
    envelope = np.asarray(
        [
            [[0.8, -0.3], [0.2, -0.9]],
            [[0.5, -0.4], [0.7, -0.1]],
        ],
        dtype=np.float32,
    )

    cache.put("fixture", "fast", envelope)
    restored = cache.get("fixture", "fast")

    assert cache.contains("fixture", "fast")
    assert restored is not None
    np.testing.assert_array_equal(restored, envelope)


def test_committed_fast_cache_does_not_probe_source_and_handles_aliases(tmp_path, monkeypatch):
    path = tmp_path / "clip.wav"
    sf.write(path, np.zeros((600, 2)), 48000)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn), closing(WaveformStore(tmp_path / "cache")) as store:
        workers.Scanner(str(path), db).run()
        stat = path.stat()
        source = stat.st_size, stat.st_mtime_ns
        peaks = np.ones((2, 30, 2), dtype=np.float64)
        key = indexed_cache_key(path, *source, WAVEFORM_CACHE_VERSION, "sig")
        # No network path resolution or source attributes on cache write.
        with monkeypatch.context() as context:
            resolve, probe = Path.resolve, Path.stat
            accesses = []

            def watch(method):
                def checked(item, *args, **kwargs):
                    if item == path:
                        accesses.append(method)
                    return method(item, *args, **kwargs)
                return checked

            context.setattr(Path, "resolve", watch(resolve))
            context.setattr(Path, "stat", watch(probe))
            store.save_waveform(str(path), "sig", "fast", peaks, source=source)
            store._pool.submit(lambda: None).result(timeout=5)
            assert not accesses
        np.testing.assert_array_equal(store.waveforms.get(key, "fast"), peaks)
        assert store.cached("sig")(path) and not store.cached("other")(path)

        # Simulate a mapped drive resolving to a different canonical name.
        canonical = tmp_path / "canonical.wav"
        os.link(path, canonical)
        monkeypatch.setattr(Path, "resolve", lambda p: canonical if p == path else resolve(p))
        monkeypatch.setattr(preview, "is_network_path", lambda _: True)
        assert store.cached("sig")(path)
        controller = MagicMock(_analysis=store.analysis, _waveform=store.waveforms)

        def read_preview():
            preview.PreviewController._prepare(controller, 1, threading.Event(), str(path), db.path, "sig", {}, 0)
            controller.failed.emit.assert_not_called()
            return controller._post_ready.call_args.args[1].analysis

        np.testing.assert_array_equal(read_preview()["fast_waveform"], peaks)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000_000))
        assert not store.cached("sig")(path)
        assert "fast_waveform" not in read_preview()


def test_pending_waveforms_coalesce_limit_memory_and_stop_on_close(tmp_path):
    gate = threading.Event()
    with closing(WaveformStore(tmp_path)) as store:
        store._pool.submit(gate.wait, 5)
        try:
            put = store.waveforms.put = MagicMock()
            peaks = np.ones((2, 16, 2))
            store.waveforms.max_items = 2
            store.waveforms.max_bytes = 2 * peaks.nbytes
            for i in (1, 2, 3, 2):
                store.save_waveform(f"{i}.wav", "", "fast", peaks * i, source=(20, 10))
            assert [p[0, 0, 0] for p in store._pending.values()] == [3, 2]
            assert store._pending_bytes == 2 * peaks.nbytes
            store.save_waveform("4.wav", "", "fast", peaks[:, :1], source=(20, 10))
            assert len(store._pending) == 2
            store.save_waveform("5.wav", "", "fast", np.ones((2, 32, 2)), source=(20, 10))
            assert len(store._pending) == 1 and store._pending_bytes == 2 * peaks.nbytes
            store.close(shutdown=MagicMock())
            assert not store._pending and not store._pending_bytes
        finally:
            gate.set()
        store._pool.submit(lambda: None).result(timeout=5)
        put.assert_not_called()


@pytest.mark.parametrize("items,limit,keep", [(2, 500, 2), (5, 35, 1)])
def test_waveform_pruning_keeps_newest_within_both_limits(tmp_path, items, limit, keep):
    cache = WaveformCache(tmp_path, max_items=items, max_bytes=limit)
    files = [tmp_path / f"{i}.fast.npy" for i in range(4)]
    for i, path in enumerate(files):
        path.write_bytes(bytes(20))
        os.utime(path, (100 + i, 100 + i))
    unrelated = tmp_path / "other.tmp"
    unrelated.touch()
    (tmp_path / "folder.npy").mkdir()
    cache.prune_disk()
    assert [p for p in files if p.is_file()] == files[-keep:]
    assert unrelated.is_file() and (tmp_path / "folder.npy").is_dir()
    cache.directory = tmp_path / "missing"
    cache.prune_disk()
