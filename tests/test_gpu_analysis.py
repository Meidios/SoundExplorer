from __future__ import annotations

import os
import threading
from concurrent.futures import CancelledError, Future
from contextlib import ExitStack, closing
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core import analysis
from soundexplorer_services import gpu_analysis, workers
from soundexplorer_services.file_tasks import MediaShutdown
from soundexplorer_services.opencl_features import FeatureKernels
from soundexplorer_services.opencl_peaks import _BUFFER_BYTES, _TILE, OpenCLPeaks


def _tiles(data):
    estimates = np.abs(data.astype(np.float64)).max(axis=1)
    for channel in data.T:
        for kernel in analysis._peak_kernels():
            np.maximum(estimates, np.abs(np.convolve(channel, kernel, "same")), out=estimates)
    return np.maximum.reduceat(estimates, np.arange(0, len(data), _TILE))


def _active():
    return False


@pytest.mark.skipif(os.name != "nt", reason="Windows OpenCL loader")
def test_driver_upload_seams_and_partial_tile_match_cpu():
    try:
        device = OpenCLPeaks()
    except (OSError, RuntimeError, ValueError, AttributeError):
        pytest.skip("No usable double-precision OpenCL GPU")
    with closing(device):
        for channels in (1, 2, 6, 8):
            boundary = (_BUFFER_BYTES // (4 * channels) - 2 * analysis._PEAK_RADIUS) // _TILE * _TILE
            data = np.zeros((boundary + _TILE + 1, channels), dtype=np.float32)
            data[boundary - 1, 0], data[boundary, -1] = 0.95, -0.95
            assert analysis.verify_peak_tiles(data, device.screen(data, _active), _TILE) == analysis._true_peak(data)
            data[-1, 0] = 1.5
            assert analysis.verify_peak_tiles(data, device.screen(data, _active), _TILE) == analysis._true_peak(data)
            data[-2, 0] = np.nan
            assert analysis.verify_peak_tiles(data, device.screen(data, _active), _TILE) is None
            assert device.screen(data, lambda: True) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows OpenCL loader")
def test_driver_fft_pairs_overlap_and_spectral_bins_match_cpu(monkeypatch):
    try:
        device = OpenCLPeaks()
    except (OSError, RuntimeError, ValueError, AttributeError):
        pytest.skip("No usable double-precision OpenCL GPU")
    with closing(device):
        device.prepare_features()
        if device._features is None:
            pytest.skip("OpenCL device cannot run the larger FFT kernels")
        upload = MagicMock(wraps=device.upload)
        monkeypatch.setattr(device, "upload", upload)
        rng = np.random.default_rng(56)
        for channels, rate, frames in (
            (1, 16000, 32768), (2, 44100, 57346), (3, 48000, 95566), (5, 48000, 65537),
            (6, 96000, 131073), (8, 192000, 195555),
        ):
            data = rng.uniform(-0.6, 0.6, size=(frames, channels)).astype(np.float32)
            data *= np.exp(-8 * np.arange(frames) / frames)[:, None]
            edge = analysis._k_block(rate)
            data[edge - 1 : edge + 1, -1] = 0.95
            upload.reset_mock()
            tiles, transforms = device.analyze(data, rate, _active)
            assert transforms is not None
            assert sum(args.args[0] is device._input for args in upload.call_args_list) == 1
            peak = analysis.verify_peak_tiles(data, tiles, _TILE)
            assert peak is not None
            for mask in (0, (1 << channels) - 1):
                expected = analysis.compute_features(data, rate, channel_mask=mask)
                actual = analysis.compute_features(
                    data, rate, channel_mask=mask, transform_result=lambda: transforms, peak_result=lambda: peak,
                )
                assert actual == expected
        # The same packed pair can contain an active LFE and a silent
        # centre. The mask must apply after unpacking, including odd layouts.
        for channels, active, mask in ((4, 2, 0x20B), (6, 3, 0x3F), (6, 5, 0x60F), (5, 4, 0x37)):
            rate = 48000
            data = np.zeros((48003, channels), dtype=np.float32)
            data[:, active] = np.sin(2 * np.pi * 80 * np.arange(len(data)) / rate) * 0.5
            _, transforms = device.analyze(data, rate, _active)
            assert transforms is not None
            expected = analysis.compute_features(data, rate, channel_mask=mask)
            actual = analysis.compute_features(data, rate, channel_mask=mask, transform_result=lambda: transforms)
            assert actual == expected
            assert (actual.integrated_lufs is None) == (active in (2, 3))
        data.fill(0)
        assert device.analyze(data, rate, _active)[1] is None
        data[0, 0] = np.nan
        assert device.analyze(data, rate, _active)[1] is None


def test_fft_failure_releases_only_transform_resources(monkeypatch):
    device = OpenCLPeaks.__new__(OpenCLPeaks)
    device._resources = ExitStack()
    device._features = None
    device._input = object()
    tiles = np.ones(256)
    monkeypatch.setattr(device, "screen", lambda *_: tiles)
    data = np.ones((32768, 2), dtype=np.float32)
    released = MagicMock()

    def setup(backend, audio, resources, table):
        resources.callback(released)
        return kernels

    kernels = MagicMock()
    kernels.self_test.side_effect = RuntimeError("unsupported local memory")
    monkeypatch.setattr("soundexplorer_services.opencl_peaks.FeatureKernels", setup)
    with closing(device):
        host = Future()
        host.set_exception(MemoryError("FFT table unavailable"))
        device.prepare_features(host)
        assert device.analyze(data, 48000, _active) == (tiles, None)
        released.assert_not_called()
        device.prepare_features()
        released.assert_called_once()
        assert device.analyze(data, 48000, _active) == (tiles, None)
        kernels.self_test.side_effect = None
        kernels.run.side_effect = RuntimeError("device busy")
        setup.supports = FeatureKernels.supports
        device.prepare_features()
        assert device.analyze(data, 48000, _active) == (tiles, None)
        assert device.analyze(data, 48000, _active) == (tiles, None)
        kernels.run.assert_called_once()
    assert released.call_count == 2


def test_loudness_gate_boundary_uses_original_filter():
    fallback = MagicMock(return_value=-55.0)
    absolute = 10 ** ((-70 + 0.691) / 10)
    assert analysis.gated_loudness(np.array([absolute]), on_boundary=fallback) == -55.0
    # Relative gate for two blocks is 0.1 * mean(1, 19) = 1.
    assert analysis.gated_loudness(np.array([1.0, 19.0]), on_boundary=fallback) == -55.0
    assert fallback.call_count == 2


def test_gpu_reductions_skip_cpu_transforms_and_preserve_transients(monkeypatch):
    rate = 48000
    data = np.random.default_rng(23).uniform(-0.6, 0.6, (48000, 2)).astype(np.float32)
    expected = analysis.compute_features(data, rate)
    mono = analysis._mono_float64(data)
    frames = np.lib.stride_tricks.sliding_window_view(mono, 2048)[::1024]
    magnitude = np.abs(np.fft.rfft(frames * np.hanning(2048))).sum(axis=0)
    spectrum = np.fft.rfft(mono, 131072)
    ac = np.fft.irfft(spectrum * np.conj(spectrum))[:960]
    energies = np.zeros(7)
    for channel in data.T:
        filtered = analysis._k_weight(channel, rate)
        energies += np.lib.stride_tricks.sliding_window_view(filtered**2, 19200)[::4800].mean(axis=1)
    result = analysis.FeatureTransforms(magnitude, ac, energies)
    monkeypatch.setattr(np.fft, "rfft", lambda *_a, **_k: pytest.fail("Duplicate CPU FFT"))
    monkeypatch.setattr(analysis, "_k_weight", lambda *_a, **_k: pytest.fail("Duplicate K-weighting"))
    actual = analysis.compute_features(data, rate, transform_result=lambda: result)
    assert actual.valid_values() == pytest.approx(expected.valid_values(), abs=1e-9, rel=0)
    assert actual.transient_density == expected.transient_density


@pytest.fixture
def backend(monkeypatch):
    monkeypatch.setattr(gpu_analysis, "os", SimpleNamespace(name="nt"))
    constructor = MagicMock()
    constructor.return_value.screen.side_effect = lambda data, _: _tiles(data)
    monkeypatch.setattr(gpu_analysis, "OpenCLPeaks", constructor)
    return constructor


@pytest.mark.parametrize("frames, channels, rate, expected", [
    (16383, 6, 48000, False), (16384, 6, 48000, True),
    (19199, 2, 48000, False), (19200, 2, 48000, True),
    (32767, 1, 96000, False), (32768, 1, 96000, True),
    (48000, 9, 48000, False),
])
def test_scan_and_decoder_share_gpu_eligibility(frames, channels, rate, expected, backend):
    assert gpu_analysis.gpu_candidate(frames, channels, rate) is expected
    with closing(gpu_analysis.GpuAnalysis()) as gpu:
        gpu.submit(np.zeros((frames, channels), np.float32), _active, sample_rate=rate)
        assert gpu.needs_warmup() is not expected


def test_scan_prepares_only_an_eligible_batch_and_never_waits_for_gpu(tmp_path, backend):
    media = tmp_path / "audio"
    media.mkdir()
    for i in range(12):
        sf.write(media / f"short-{i}.wav", np.zeros(1200), 48000)
    for i in range(workers._GPU_WARMUP_FILES - 1):
        sf.write(media / f"first-{i}.wav", np.zeros(19200), 48000)
    started, release = threading.Event(), threading.Event()

    def hold_self_test(inputs):
        assert inputs.done()
        started.set()
        assert release.wait(10)

    backend.return_value.prepare_features.side_effect = hold_self_test
    db = workers.AudioDatabase(str(tmp_path / "scan.db"))
    with closing(db.conn), closing(gpu_analysis.GpuAnalysis()) as gpu:
        workers.Scanner(str(media), db, gpu=gpu).run()
        assert gpu.needs_warmup()
        # Unchanged headers and short clips must not count towards the threshold.
        sf.write(media / "one.wav", np.zeros(19200), 48000)
        workers.Scanner(str(media), db, gpu=gpu).run()
        backend.assert_not_called()
        for i in range(workers._GPU_WARMUP_FILES):
            sf.write(media / f"more-{i}.wav", np.zeros(19200), 48000)
        try:
            workers.Scanner(str(media), db, gpu=gpu).run()
            assert started.wait(5)
            assert not gpu.needs_warmup()
            startup = gpu.warm_up()
            assert not startup.done()
            assert gpu.submit(np.zeros((19200, 2), np.float32), _active, sample_rate=48000) is None
        finally:
            release.set()
        startup.result(timeout=5)
        assert gpu.warm_up() is startup
        backend.assert_called_once()
    assert gpu.warm_up() is None


def test_resumed_batch_allows_start_on_first_eligible_decode(tmp_path, monkeypatch):
    media = tmp_path / "audio"
    media.mkdir()
    for i in range(workers._GPU_WARMUP_FILES):
        sf.write(media / f"{i}.wav", np.zeros(32768), 48000)
    db = workers.AudioDatabase(str(tmp_path / "resume.db"))
    with closing(db.conn), closing(gpu_analysis.GpuAnalysis()) as gpu:
        workers.Scanner(str(media), db).run()
        submit = MagicMock(return_value=None)
        monkeypatch.setattr(gpu, "submit", submit)
        workers.AnalysisCoordinator(db.path, gpu=gpu).run()
        assert submit.call_count == workers._GPU_WARMUP_FILES
        assert submit.call_args_list[0].kwargs["allow_start"]


def test_optional_device_lifetime_and_live_switch(backend):
    data = np.random.default_rng(3).standard_normal((65537, 2), dtype=np.float32)
    with closing(gpu_analysis.GpuAnalysis(False)) as gpu:
        assert not gpu.needs_warmup()
        assert gpu.warm_up() is None
        assert gpu.submit(data, _active) is None
        gpu.set_enabled(True)
        for invalid in (data[:12000], data[:, ::-1], data[:, 0], data.astype(np.float64)):
            assert gpu.submit(invalid, _active) is None
        assert gpu.submit(data, lambda: True) is None
        assert gpu.submit(data, _active, allow_start=False) is None
        backend.assert_not_called()
        assert gpu.submit(data, _active) is None
        gpu._startup.result(timeout=5)
        for _ in range(2):
            task = gpu.submit(data, _active, allow_start=False)
            task.result(timeout=5)
            assert gpu.result(task, data) == analysis._true_peak(data)
        backend.assert_called_once()
        gpu.set_enabled(False)
        assert gpu.submit(data, _active) is None
        gpu.set_enabled(True)
        gpu.submit(data, _active)
        gpu._startup.result(timeout=5)
        assert backend.call_count == 2
        backend.return_value.close.assert_called_once()
    assert backend.return_value.close.call_count == 2
    assert gpu.submit(data, _active) is None


@pytest.mark.parametrize("failure", ["missing", "self-test", "dispatch"])
def test_failure_keeps_cpu_analysis_and_does_not_retry_per_file(backend, failure):
    data = np.full((48000, 1), 0.5, np.float32)
    if failure == "missing":
        backend.side_effect = OSError("no driver")
    elif failure == "self-test":
        backend.return_value.screen.side_effect = lambda *_: np.zeros(3)
    with closing(gpu_analysis.GpuAnalysis()) as gpu:
        gpu.submit(data, _active)
        gpu._startup.result(timeout=5)
        if failure == "dispatch":
            backend.return_value.screen.side_effect = RuntimeError("device lost")
            task = gpu.submit(data, _active)
            assert task.result(timeout=5) is None
            assert gpu.result(task, data) is None
        for _ in range(4):
            assert gpu.submit(data, _active) is None
        backend.assert_called_once()
        assert backend.return_value.close.call_count == (failure != "missing")


def test_gpu_backpressure_cancellation_and_async_shutdown(backend):
    data = np.ones((48000, 2), dtype=np.float32)
    gpu = gpu_analysis.GpuAnalysis()
    gpu.submit(data, _active)
    gpu._startup.result(timeout=5)
    started, release, stopped = threading.Event(), threading.Event(), threading.Event()

    def slow(samples, cancelled):
        started.set()
        assert release.wait(5)
        if cancelled():
            stopped.set()
        return None

    backend.return_value.screen.side_effect = slow
    shutdown = MediaShutdown()
    try:
        tasks = [gpu.submit(data, _active) for _ in range(3)]
        assert started.wait(5)
        assert all(tasks)
        assert gpu.submit(data, _active) is None
        assert gpu.result(tasks[0], data) is None
        gpu.close(shutdown)
        shutdown.start()
        assert gpu.submit(data, _active) is None
        assert not shutdown.wait(10)
    finally:
        release.set()
        assert shutdown.wait(5000)
        gpu.close()
    backend.return_value.close.assert_called_once()
    assert stopped.is_set()
    assert all(t.result() is None for t in tasks)


def test_transform_queue_timeout_does_not_block_cpu_fallback(backend):
    data = np.ones((24000, 2), dtype=np.float32)
    started, release = threading.Event(), threading.Event()

    def wait_for_release(*_):
        started.set()
        release.wait(5)
        return None

    backend.return_value.analyze.side_effect = wait_for_release
    with closing(gpu_analysis.GpuAnalysis()) as gpu:
        assert gpu.submit(data, _active, sample_rate=96000) is None
        backend.assert_not_called()
        assert gpu.submit(data, _active, sample_rate=48000) is None
        gpu._startup.result(timeout=5)
        try:
            tasks = [gpu.submit(data, _active, sample_rate=48000) for _ in range(6)]
            assert started.wait(5) and all(tasks)
            assert gpu.submit(data, _active, sample_rate=48000) is None
            assert gpu.transforms(tasks[0], data, 48000) is None
            assert not tasks[0].done()
        finally:
            release.set()


@pytest.mark.parametrize("channels", [1, 2, 6, 8])
def test_gpu_tile_boundaries_and_float_rounding_match_cpu(channels):
    data = np.random.default_rng(channels).uniform(-0.2, 0.2, (131073, channels)).astype(np.float32)
    for edge in (0, 127, 128, 65535, 65536, 131072):
        data[edge : edge + 2, -1] = -0.95
        maxima = np.nextafter(_tiles(data), np.inf)
        assert analysis.verify_peak_tiles(data, maxima, _TILE) == analysis._true_peak(data)
    assert analysis.verify_peak_tiles(data, maxima * 1.5, _TILE) is None
    assert analysis.verify_peak_tiles(data, maxima[:-1], _TILE) is None
    maxima[0] = np.inf
    assert analysis.verify_peak_tiles(data, maxima, _TILE) is None
    data.fill(0)
    assert analysis.verify_peak_tiles(data, _tiles(data), _TILE) is None


def test_analysis_persists_identical_values_with_and_without_verified_peaks(tmp_path, monkeypatch):
    path = tmp_path / "sample.wav"
    samples = np.random.default_rng(42).uniform(-0.8, 0.8, (65537, 2)).astype(np.float32)
    sf.write(path, samples, 48000, subtype="PCM_24")
    db = workers.AudioDatabase(str(tmp_path / "test.db"))

    def completed(data, _, *, allow_start, sample_rate):
        assert not allow_start
        task = Future()
        task.set_result((_tiles(data), None))
        return task

    with closing(db.conn), closing(gpu_analysis.GpuAnalysis()) as gpu:
        workers.Scanner(str(path), db).run()
        monkeypatch.setattr(gpu, "submit", completed)
        first = workers.AnalysisCoordinator(db.path, gpu=gpu)
        first.run()
        row = dict(db.get_by_path(str(path)))
        assert row["analysis_state"] == "ready" and first.gpu_peaks == 1
        assert first.gpu_candidates == first.gpu_submitted == 1
        with db.conn:
            db.queue_analysis(str(path))
        second = workers.AnalysisCoordinator(db.path, settings={"enable_gpu_analysis": False})
        second.run()
        assert second.gpu_candidates == 1 and second.gpu_submitted == second.gpu_peaks == 0
        assert dict(db.get_by_path(str(path))) == row
    peak = MagicMock()
    with pytest.raises(CancelledError):
        analysis.compute_features(samples, 48000, cancelled=lambda: True, peak_result=peak)
    peak.assert_not_called()

def test_prefer_dedicated_adapter_and_keep_candidates_without_unified_property():
    from soundexplorer_services.opencl_peaks import _device_rank

    shared = _device_rank(1, 128, 32 << 30)
    unknown = _device_rank(None, 32, 8 << 30)
    discrete = _device_rank(0, 24, 6 << 30)
    assert discrete > unknown > shared
    assert _device_rank(0, 84, 16 << 30) > discrete
