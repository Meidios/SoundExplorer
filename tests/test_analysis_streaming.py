from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core import analysis
from soundexplorer_core.analysis import (
    _true_peak,
    compute_features,
    downsample_multichannel_envelope,
    multichannel_waveform_envelope,
    quick_audio_summary,
    stream_waveform_and_prefix,
    stream_waveform_envelope,
    waveform_envelope,
)


def _write_stereo_wave(path: Path, frames: int = 1_000, sample_rate: int = 1_000) -> np.ndarray:
    time = np.arange(frames, dtype=np.float32) / sample_rate
    data = np.column_stack((0.8 * np.sin(2 * np.pi * 17 * time), 0.4 * np.cos(2 * np.pi * 31 * time)))
    sf.write(path, data, sample_rate, subtype="FLOAT")
    return data


def test_streaming_waveform_and_prefix_share_one_pass(tmp_path: Path) -> None:
    wave = tmp_path / "stereo.wav"
    data = _write_stereo_wave(wave)

    envelope, prefix, sample_rate, frames, bytes_read, read_seconds = stream_waveform_and_prefix(
        wave,
        37,
        prefix_seconds=0.125,
        block_frames=113,
    )

    assert sample_rate == 1_000
    assert frames == len(data)
    assert bytes_read == data.nbytes
    assert read_seconds >= 0
    np.testing.assert_allclose(prefix, data[:125], atol=1e-6)
    assert envelope == multichannel_waveform_envelope(data, 37)


@pytest.mark.parametrize("channels", [1, 2, 6])
def test_mono_overview_matches_streaming_across_block_boundaries(tmp_path, channels):
    path = tmp_path / "mono-preview.wav"
    samples = np.random.default_rng(5).uniform(-1, 1, (95566, channels)).astype("float32")
    sf.write(path, samples, 48000, subtype="FLOAT")
    direct = stream_waveform_and_prefix(path, 240, mono=True)
    streamed = stream_waveform_and_prefix(path, 240, mono=True, prefix_seconds=0.5)
    assert direct[0] == streamed[0] == (waveform_envelope(samples, 240),)
    np.testing.assert_array_equal(direct[1], samples)
    assert direct[4] == streamed[4] == samples.nbytes


def test_fast_preview_reads_sequential_blocks_and_never_returns_partial_peaks(tmp_path, monkeypatch):
    path = tmp_path / "fast.wav"
    data = _write_stereo_wave(path, frames=131_073, sample_rate=48_000)
    read = sf.SoundFile.read
    lengths = []

    def track(stream, *args, **kwargs):
        part = read(stream, *args, **kwargs)
        lengths.append(len(part))
        return part

    monkeypatch.setattr(sf.SoundFile, "read", track)
    assert stream_waveform_envelope(path, 1200) == multichannel_waveform_envelope(data, 1200)
    assert lengths == [65_536, 65_536, 1]
    lengths.clear()
    assert stream_waveform_envelope(path, 1200, wait_for_io=lambda: not lengths) == ()
    assert lengths == [65_536]
    monkeypatch.setattr(sf.SoundFile, "read", lambda *_a, **_kw: data[:0])
    with pytest.raises(OSError, match="Incomplete"):
        stream_waveform_envelope(path, 1200)


@pytest.mark.parametrize("subtype", ["PCM_16", "PCM_24", "FLOAT"])
def test_small_wav_buffer_reads_once_and_decodes_the_same_samples(tmp_path, monkeypatch, subtype):
    from io import BytesIO

    path = tmp_path / "音效.wav"
    data = np.random.default_rng(11).uniform(-1, 1, (12000, 2)).astype(np.float32)
    sf.write(path, data, 48000, subtype=subtype)
    payload = path.read_bytes()
    reference = stream_waveform_and_prefix(path, 2400)
    calls = []

    class Remote(BytesIO):
        def read(self, size=-1):
            calls.append(size)
            return super().read(size)

    def open_source(name, mode, buffering):
        assert (name, mode, buffering) == (path, "rb", 0)
        return Remote(payload)

    monkeypatch.setattr(analysis, "open", open_source, raising=False)
    timing = []
    result = stream_waveform_and_prefix(path, 2400, buffer_bytes=len(payload), on_open=timing.append)
    assert calls == [len(payload) + 1]
    assert len(timing) == 1 and timing[0] >= 0
    assert result[0] == reference[0] and result[2:5] == reference[2:5]
    np.testing.assert_array_equal(result[1], reference[1])
    for size in (len(payload) - 1, len(payload) + 1):
        with pytest.raises(OSError, match="size changed"):
            stream_waveform_and_prefix(path, buffer_bytes=size)
    calls.clear()
    gates = iter((True, False))
    cancelled = stream_waveform_and_prefix(path, buffer_bytes=len(payload), wait_for_io=lambda: next(gates))
    assert not calls and not cancelled[4] and not len(cancelled[1])


def test_buffered_read_metrics_exclude_in_memory_decode(tmp_path, monkeypatch):
    from types import SimpleNamespace

    path = tmp_path / "short.wav"
    _write_stereo_wave(path)
    clock = [0.0]
    decoder = sf.SoundFile

    def open_source(*args, **kwargs):
        clock[0] += 0.015
        return open(*args, **kwargs)

    def slow_decoder(*args, **kwargs):
        clock[0] += 0.25
        return decoder(*args, **kwargs)

    monkeypatch.setattr(analysis, "open", open_source, raising=False)
    monkeypatch.setattr(analysis, "time", SimpleNamespace(perf_counter=lambda: clock[0]))
    monkeypatch.setattr(sf, "SoundFile", slow_decoder)
    opens = []
    result = stream_waveform_and_prefix(path, buffer_bytes=path.stat().st_size, on_open=opens.append)
    assert opens == [0.015] and result[-1] == 0.015


def test_k_response_shared_by_concurrent_requests(monkeypatch):
    from soundexplorer_services import opencl_features

    rate = 48000
    monkeypatch.setattr(analysis, "_k_responses", OrderedDict())
    original = analysis._biquad_coefficients
    started, release = Event(), Event()
    builds = []

    def coefficients(sample_rate, kind):
        if sample_rate == rate and kind == "shelf":
            builds.append(sample_rate)
            started.set()
            assert release.wait(10)
        return original(sample_rate, kind)

    monkeypatch.setattr(analysis, "_biquad_coefficients", coefficients)
    with ThreadPoolExecutor(6) as pool:
        first = pool.submit(analysis._k_response, rate)
        try:
            assert started.wait(10)
            # The upload path and CPU workers must join the same build.
            others = [pool.submit(fn, rate) for fn in (analysis._k_response, opencl_features._k_response) * 2]
            other_rate = pool.submit(analysis._k_response, 96000).result(timeout=10)
        finally:
            release.set()
        response = first.result(timeout=10)
        assert builds == [rate]
        assert all(job.result(timeout=10) is response for job in others)
    assert not response.flags.writeable
    assert analysis._k_response(rate) is response
    assert other_rate is not response


def test_k_response_failure_releases_waiters_and_allows_retry(monkeypatch):
    monkeypatch.setattr(analysis, "_k_responses", OrderedDict())
    waiting = Event()

    class ObservedFuture(Future):
        def result(self, timeout=None):
            waiting.set()
            return super().result(timeout=10)

    def fail(rate):
        assert waiting.wait(10)
        raise RuntimeError("Failed to build response")

    with monkeypatch.context() as patch, ThreadPoolExecutor(2) as pool:
        patch.setattr(analysis, "Future", ObservedFuture)
        patch.setattr(analysis, "_build_k_response", fail)
        requests = [pool.submit(analysis._k_response, 48000) for _ in range(2)]
        for request in requests:
            with pytest.raises(RuntimeError, match="Failed to build"):
                request.result(timeout=10)
    np.testing.assert_array_equal(analysis._k_response(48000), analysis._build_k_response(48000))


def test_k_response_evicts_least_recent_rate(monkeypatch):
    monkeypatch.setattr(analysis, "_k_responses", OrderedDict())
    rates = (48000, 44100, 32000, 96000)
    cached = [analysis._k_response(rate) for rate in rates]
    assert analysis._k_response(48000) is cached[0]
    analysis._k_response(88200)
    assert analysis._k_response(48000) is cached[0]
    reloaded = analysis._k_response(44100)
    assert reloaded is not cached[1]
    np.testing.assert_array_equal(reloaded, cached[1])


@pytest.mark.parametrize("remaining", [1, 2197, 28672])
def test_weighting_reused_buffer_does_not_leak_previous_samples(remaining):
    step = analysis._k_block(96000)
    data = np.random.default_rng(25).normal(size=2 * step + remaining).astype(np.float32)
    expected = np.zeros(len(data), dtype=np.float64)
    response = analysis._k_response(96000)
    for start in range(0, len(data), step):
        spectrum = np.fft.rfft(data[start:start + step].astype(np.float64), analysis._K_FFT)
        filtered = np.fft.irfft(spectrum * response, analysis._K_FFT)
        expected[start:start + len(filtered)] += filtered[:len(data) - start]
    np.testing.assert_array_equal(analysis._k_weight(data, 96000), expected)


def test_harmonicity_scratch_is_private_and_reusable_after_longer_files():
    barrier = Barrier(2, timeout=10)

    def analyze(seed):
        rng = np.random.default_rng(seed)
        for rate, frames in [(96000, 99000), (48000, 12000), (44100, 45678)]:
            data = rng.normal(size=frames)
            part = data[:rate]
            fft_size = 1 << (2 * len(part) - 1).bit_length()
            spectrum = np.fft.rfft(part, fft_size)
            ac = np.fft.irfft(spectrum * np.conj(spectrum))
            expected = np.clip(np.max(ac[rate // 2000:rate // 50]) / ac[0], 0, 1) * 100
            barrier.wait()
            assert compute_features(data, rate).harmonicity == round(float(expected), 9)
        return analysis._fft_buffers(32768)[0]

    with ThreadPoolExecutor(2) as pool:
        left, right = pool.map(analyze, [61, 73])
    assert not np.shares_memory(left, right)


@pytest.mark.parametrize("frames,bins", [(11, 11), (48001, 131), (96000, 2400)])
def test_batched_spectral_colors_match_individual_centered_windows(frames, bins, monkeypatch):
    from soundexplorer_services.workers import _compute_spectral_colors, _spectral_fc

    rate = 48000
    mono = np.random.default_rng(813).normal(size=frames).astype(np.float32)
    mono[frames // 2:] = 0
    padded = np.pad(mono, (1024, 1024))
    win = np.hanning(2048).astype(np.float32)
    freqs = np.fft.rfftfreq(2048, 1 / rate)
    expected = []
    step = frames / bins
    for index in range(bins):
        center = int(index * step + step / 2)
        mag = np.abs(np.fft.rfft(padded[center:center + 2048] * win))
        if mag.sum() < 1e-10:
            expected.append((60, 60, 60))
        else:
            centroid = (freqs * mag).sum() / mag.sum()
            t = (np.log2(np.clip(centroid, 80, 16000)) - np.log2(80)) / (np.log2(16000) - np.log2(80))
            expected.append(_spectral_fc(t))
    fft = np.fft.rfft
    calls = []

    def track(block, **kwargs):
        calls.append(block.shape)
        return fft(block, **kwargs)

    monkeypatch.setattr(np.fft, "rfft", track)
    assert _compute_spectral_colors(mono, rate, bins) == expected
    assert len(calls) == (bins + 63) // 64
    np.testing.assert_array_equal(mono, padded[1024:-1024])
    with pytest.raises(CancelledError):
        _compute_spectral_colors(mono, rate, bins, cancelled=lambda: True)


def test_mono_thumbnail_spans_the_file_beyond_the_multichannel_prefix(tmp_path: Path) -> None:
    wave = tmp_path / "long.wav"
    data = _write_stereo_wave(wave, frames=1379)
    envelope, prefix, _, frames, bytes_read, _ = stream_waveform_and_prefix(
        wave, 240, mono=True, prefix_seconds=0.125, block_frames=113
    )
    assert frames == len(data) and bytes_read == data.nbytes
    assert envelope == (waveform_envelope(data, 240),)
    np.testing.assert_array_equal(prefix, data[:125])


def test_quick_summary_retains_only_bounded_short_audio(tmp_path: Path) -> None:
    wave = tmp_path / "short.wav"
    data = _write_stereo_wave(wave, frames=200, sample_rate=100)

    retained = quick_audio_summary(
        wave,
        bins=20,
        exact_seconds=30,
        retain_analysis_data=True,
        max_full_decode_bytes=data.nbytes,
        allow_random_sampling=False,
    )
    skipped = quick_audio_summary(
        wave,
        bins=20,
        exact_seconds=30,
        retain_analysis_data=True,
        max_full_decode_bytes=data.nbytes - 1,
        allow_random_sampling=False,
    )

    assert retained.analysis_data is not None
    assert len(retained.waveform) == 20
    assert skipped.analysis_data is None
    assert skipped.waveform == ()


def test_streaming_pass_obeys_io_gate_before_audio_read(tmp_path: Path) -> None:
    wave = tmp_path / "paused.wav"
    _write_stereo_wave(wave)

    envelope, prefix, _sample_rate, _frames, bytes_read, _seconds = stream_waveform_and_prefix(
        wave,
        100,
        wait_for_io=lambda: False,
    )

    assert envelope == ()
    assert len(prefix) == 0
    assert bytes_read == 0


def test_prefix_only_stops_exactly_at_the_analysis_limit(tmp_path: Path) -> None:
    wave = tmp_path / "prefix.wav"
    data = _write_stereo_wave(wave)
    envelope, prefix, rate, frames, decoded, _ = stream_waveform_and_prefix(
        wave, bins=0, prefix_seconds=0.125, block_frames=113
    )
    assert not envelope and rate == 1000 and frames == len(data)
    assert decoded == data[:125].nbytes
    np.testing.assert_array_equal(prefix, data[:125])
    calls = 0

    def pause() -> bool:
        nonlocal calls
        calls += 1
        return calls < 3

    envelope, prefix, _, _, decoded, _ = stream_waveform_and_prefix(wave, bins=0, block_frames=113, wait_for_io=pause)
    assert not envelope and not len(prefix) and decoded == data[:113].nbytes


@pytest.mark.parametrize("frames", [13, 65537, 131073])
@pytest.mark.parametrize("channels", [1, 2, 6])
def test_channel_peak_matches_full_convolution_across_read_boundaries(frames: int, channels: int) -> None:
    data = np.random.default_rng(23).uniform(-0.1, 0.1, size=(frames, channels)).astype(np.float32)
    edge = min(frames - 1, 65536)
    data[edge - 1, 0], data[edge, -1] = -0.95, 0.95
    taps = np.arange(-12, 13, dtype=np.float64)
    peak = np.max(np.abs(data))
    for phase in (0.25, 0.5, 0.75):
        kernel = np.sinc(taps - phase) * np.hanning(len(taps))
        for channel in data.T:
            values = np.convolve(channel, kernel / np.sum(kernel), mode="full")[12:12 + frames]
            peak = max(peak, np.max(np.abs(values)))
    assert _true_peak(data) == pytest.approx(peak, abs=1e-12, rel=0)


@pytest.mark.parametrize("frames", [2, 4096, 8193, 65536, 65537, 131073])
def test_peak_shortlist_preserves_exact_interpolation_and_padding(frames: int) -> None:
    rng = np.random.default_rng(frames)
    data = rng.uniform(-0.5, 0.5, (frames, 2)).astype(np.float32)

    def verify(samples):
        peak = float(np.max(np.abs(samples)))
        for channel in samples.reshape(len(samples), -1).T:
            for kernel in analysis._peak_kernels():
                values = np.convolve(channel, kernel, "full")[12:12 + len(samples)]
                peak = max(peak, float(np.max(np.abs(values))))
        assert _true_peak(samples) == peak

    verify(data)
    verify(data[:, 0])
    data *= np.exp(-np.arange(frames)[:, None] * (12 / frames))
    data[:2] = (1, -1)
    verify(data)
    data.fill(0)
    verify(data)
    # Adjacent tiles, a block boundary and a partial final tile can tie.
    for edge in (256, 65536, frames - 1):
        data[edge - 1 : edge + 1] = (-0.93, 0.93)
    verify(data)
    verify(data[::-1])


def test_true_peak_skips_quiet_tails_and_rechecks_dense_peaks(monkeypatch):
    rng = np.random.default_rng(22)
    data = rng.uniform(-0.5, 0.5, (3 * 65536, 2)).astype(np.float32)
    data[65536 - 2 * analysis._PEAK_RADIUS :] *= 0.001
    lengths = []
    convolve = np.convolve

    def track(signal, *args, **kwargs):
        lengths.append(len(signal))
        return convolve(signal, *args, **kwargs)

    monkeypatch.setattr(np, "convolve", track)
    assert _true_peak(data) > 0.5
    assert len(lengths) == 3 and max(lengths) <= 256 + 3 * analysis._PEAK_RADIUS
    data[-1, 0] = np.nan
    assert np.isnan(_true_peak(data))


def test_brightness_uses_one_scale_across_sample_rates():
    values = []
    for rate in (44100, 48000, 96000, 192000):
        t = np.arange(rate // 4) / rate
        tone = np.hanning(len(t)) * np.sin(2 * np.pi * 13000 * t)
        values.append(compute_features(tone, rate).brightness)
    assert values == pytest.approx([100 * 13000 / 24000] * 4, abs=0.2)


def test_region_detection_crosses_stream_boundaries_and_the_five_minute_mark(tmp_path):
    import soundfile as sf

    from soundexplorer_services.workers import WaveformWorker

    rate = 8000
    path = tmp_path / "series.wav"
    samples = np.zeros((rate * 302, 2), dtype=np.float32)
    for start in (65024, 299 * rate, 301 * rate):
        samples[start:start + 960] = [0.8, -0.8]
    sf.write(path, samples, rate)
    worker = WaveformWorker(str(path), 2400, {"enable_spectral_colors": False})
    found = []
    worker.regionsReady.connect(lambda _, regions: found.extend(regions))
    worker.run()
    assert [(round(a * len(samples)), round(b * len(samples))) for a, b in found] == [
        (start, start + 960) for start in (65024, 299 * rate, 301 * rate)]


def reference_lufs_48k(audio):
    # BS.1770, 48 kHz reference coefficients. Independent IIR and gate implementation.
    from scipy.signal import sosfilt

    filtered = sosfilt([
        [1.53512485958697, -2.69169618940638, 1.19839281085285, 1, -1.69065929318241, 0.73248077421585],
        [1, -2, 1, 1, -1.99004745483398, 0.99007225036621],
    ], audio, axis=0)
    power = np.square(filtered) @ [1, 1, 1, 0, 1.41, 1.41]
    gates = np.array([power[i:i + 19200].mean() for i in range(0, len(audio) - 19199, 4800)])
    active = gates[gates > 10 ** ((-70 + 0.691) / 10)]
    return -0.691 + 10 * np.log10(active[active > active.mean() / 10].mean())


def test_six_channel_features_preserve_spectral_calibration_at_48k() -> None:
    rate = 48000
    t = np.arange(72000) / rate
    audio = np.column_stack([(0.025 + 0.01 * k) * np.sin((k + 2) * 2 * np.pi * 173 * t) for k in range(6)]).astype(
        np.float32
    )
    audio[65535:65537, 4] = -0.95
    result = compute_features(audio, rate)
    assert result.analysis_version == 5
    assert result.integrated_lufs == pytest.approx(reference_lufs_48k(audio), abs=1e-7)
    assert result.true_peak_db == pytest.approx(20 * np.log10(_true_peak(audio)), abs=1e-12)
    assert result.rms_db == pytest.approx(-36.320080802686874, abs=1e-8)
    assert result.brightness == pytest.approx(5.521748373818196, abs=1e-8)
    assert result.spectral_rolloff == 1218.75
    assert result.transient_density == 22.0


def test_feature_computation_stops_between_blocks() -> None:
    checks = 0

    def cancelled() -> bool:
        nonlocal checks
        checks += 1
        return checks == 3

    with pytest.raises(CancelledError):
        compute_features(np.zeros((131073, 6), dtype=np.float32), 48000, cancelled=cancelled)


def test_envelopes_preserve_signed_extrema_and_rounding() -> None:
    rng = np.random.default_rng(77)
    for frames, channels, bins in [(1, 1, 5), (7, 2, 15), (149, 6, 13), (48001, 2, 240)]:
        data = rng.uniform(-1, 1, (frames, channels)).astype(np.float32)
        data[:, 0] = -np.abs(data[:, 0])
        data[0, 0] = -0.123455
        edges = np.linspace(0, frames, min(frames, bins) + 1, dtype=np.int64)

        def expected(samples):
            return tuple(
                (round(float(part.max()), 5), round(float(part.min()), 5))
                for part in (samples[a:b] for a, b in zip(edges, edges[1:]))
            )

        assert waveform_envelope(data, bins) == expected(data.mean(axis=1))
        assert waveform_envelope(data[:, 0], bins) == expected(data[:, 0])
        envelope = multichannel_waveform_envelope(data, bins)
        assert envelope == tuple(expected(channel) for channel in data.T)
        target = max(1, bins // 3)
        reduced = downsample_multichannel_envelope(envelope, target)
        bounds = np.linspace(0, len(envelope[0]), min(target, len(envelope[0])) + 1, dtype=np.int64)
        for source, result in zip(envelope, reduced, strict=True):
            parts = np.asarray(source, dtype=np.float32)
            assert result == tuple(
                (round(float(parts[a:b, 0].max()), 5), round(float(parts[a:b, 1].min()), 5))
                for a, b in zip(bounds, bounds[1:])
            )
    for func in (waveform_envelope, multichannel_waveform_envelope):
        assert func(np.empty((0, 2)), 10) == ()
        assert func(np.ones(3), 0) == ()


def test_packed_scan_waveforms_match_legacy_rounding_and_shape(tmp_path: Path) -> None:
    rng = np.random.default_rng(9527)
    path = tmp_path / "扫描峰值.wav"
    for channels in (1, 2, 6):
        data = rng.uniform(-1.5, 1.5, (2531, channels)).astype(np.float32)
        data[:6, 0] = [0.015625, -0.015625, 0.046875, -0.046875, -0.0, 0.123455]
        sf.write(path, data, 48000, subtype="FLOAT")
        for detail_bins in (0, 37, 2400, 3000):
            original = quick_audio_summary(path, detail_bins=detail_bins)
            packed = quick_audio_summary(path, detail_bins=detail_bins, packed_waveforms=True)
            assert packed.waveform == original.waveform
            assert np.array_equal(packed.head, original.head)
            for field in ("fast_waveform", "detail_waveform"):
                reference = getattr(original, field)
                result = getattr(packed, field)
                if reference is None:
                    assert result is None
                    continue
                assert isinstance(result, np.ndarray) and not result.flags.writeable
                assert np.array_equal(result, np.asarray(reference))
                assert np.array_equal(np.signbit(result), np.signbit(reference))
