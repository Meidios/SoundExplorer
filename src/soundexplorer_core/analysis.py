from __future__ import annotations

import io
import json
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass, fields
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Mapping

import numpy as np
import soundfile as sf  # type: ignore[import-untyped]

ANALYSIS_VERSION = 5
WAVEFORM_CACHE_VERSION = 4
PREVIEW_VERSION = 3
LIST_WAVEFORM_BINS = 240
MAIN_FAST_WAVEFORM_BINS = 1200
DETAIL_WAVEFORM_BINS = 2400
MAX_TRANSFORM_SAMPLES = 4 * 1024 * 1024
SMALL_CLIP_BYTES = 512 * 1024
NETWORK_BUFFER_BYTES = 2 * 1024 * 1024
# Kept as an internal compatibility alias while callers migrate to the
# purpose-specific name.
QUICK_WAVEFORM_BINS = LIST_WAVEFORM_BINS


@dataclass(frozen=True, slots=True)
class AudioFeatureVector:
    rms_db: float | None
    peak_db: float | None
    brightness: float | None
    harmonicity: float | None
    noisiness: float | None
    integrated_lufs: float | None
    true_peak_db: float | None
    crest_factor_db: float | None
    spectral_rolloff: float | None
    spectral_flatness: float | None
    zero_crossing_rate: float | None
    transient_density: float | None
    log_duration: float | None
    analysis_version: int = ANALYSIS_VERSION

    def valid_values(self) -> dict[str, float]:
        return {
            item.name: float(value)
            for item in fields(self)
            if item.name != "analysis_version"
            and (value := getattr(self, item.name)) is not None
            and math.isfinite(float(value))
        }


@dataclass(frozen=True, slots=True)
class RobustStatistics:
    median: dict[str, float]
    iqr: dict[str, float]


def feature_vector_from_mapping(row: Mapping[str, Any]) -> AudioFeatureVector:
    def value(name: str, missing_below: float | None = None) -> float | None:
        try:
            result = row[name]
        except (KeyError, IndexError):
            return None
        if result is None:
            return None
        number = float(result)
        return None if missing_below is not None and number < missing_below else number

    # Inactive libraries can still be waiting for their first v5 pass.
    # Keep compatible timbre fields available during the transition.
    try:
        current_levels = row["analysis_version"] == ANALYSIS_VERSION
    except (KeyError, IndexError):
        current_levels = True
    if current_levels and "analysis_state" in row.keys():
        current_levels = row["analysis_state"] == "ready"
    return AudioFeatureVector(
        value("loudness_rms", -900),
        value("loudness_peak", -900),
        value("brightness", 0),
        value("harmonicity", 0),
        value("noisiness", 0),
        value("integrated_lufs") if current_levels else None,
        value("true_peak") if current_levels else None,
        value("crest_factor") if current_levels else None,
        value("spectral_rolloff"),
        value("spectral_flatness"),
        value("zero_crossing_rate"),
        value("transient_density"),
        value("log_duration"),
    )


_ChannelEnvelope = tuple[tuple[tuple[float, float], ...], ...]


def _rounded_pairs(upper: np.ndarray, lower: np.ndarray) -> tuple[tuple[float, float], ...]:
    # Input extrema are float32. Their product with 100000 is exact in
    # float64, including halfway cases, so this matches round(float(x), 5).
    high = np.round(upper.astype(np.float64), 5)
    low = np.round(lower.astype(np.float64), 5)
    return tuple(zip(high.tolist(), low.tolist()))


@dataclass(frozen=True, slots=True)
class QuickAudioSummary:
    sample_rate: int
    channels: int
    frames: int
    duration: float
    subtype: str
    waveform: tuple[tuple[float, float], ...]
    fast_waveform: _ChannelEnvelope | np.ndarray | None
    detail_waveform: _ChannelEnvelope | np.ndarray | None
    head: np.ndarray
    analysis_data: np.ndarray | None = None


def _mono_float32(array: np.ndarray) -> np.ndarray:
    if array.shape[1] == 1:
        return array[:, 0]
    if array.shape[1] == 2:
        return (array[:, 0] + array[:, 1]) * np.float32(0.5)
    return array.mean(axis=1)


@lru_cache(maxsize=128)
def _waveform_grid(frames: int, bins: int) -> np.ndarray:
    edges = np.linspace(0, frames, bins + 1, dtype=np.int64)
    edges.setflags(write=False)
    return edges


def _waveform_edges(frames: int, bins: int) -> np.ndarray:
    if bins <= DETAIL_WAVEFORM_BINS:
        return _waveform_grid(frames, bins)
    return np.linspace(0, frames, bins + 1, dtype=np.int64)


def waveform_envelope(data: np.ndarray, bins: int) -> tuple[tuple[float, float], ...]:
    """Return true positive/negative extrema without inventing mirrored samples."""
    array = np.asarray(data, dtype=np.float32)
    if array.ndim == 2:
        mono = _mono_float32(array)
    elif array.ndim == 1:
        mono = array
    else:
        raise ValueError("Audio must be a one- or two-dimensional array.")
    if len(mono) == 0 or bins <= 0:
        return ()
    count = min(int(bins), len(mono))
    edges = _waveform_edges(len(mono), count)
    maxima = np.maximum.reduceat(mono, edges[:-1])
    minima = np.minimum.reduceat(mono, edges[:-1])
    return _rounded_pairs(maxima, minima)


def _channel_extrema(data: np.ndarray, bins: int) -> tuple[np.ndarray, np.ndarray]:
    array = np.asarray(data, dtype=np.float32)
    if array.ndim == 1:
        array = array[:, None]
    if array.ndim != 2:
        raise ValueError("Audio must be a one- or two-dimensional array.")
    if len(array) == 0 or bins <= 0:
        return np.empty((0, 0)), np.empty((0, 0))
    count = min(int(bins), len(array))
    edges = _waveform_edges(len(array), count)
    maxima = np.maximum.reduceat(array, edges[:-1], axis=0)
    minima = np.minimum.reduceat(array, edges[:-1], axis=0)
    return maxima.T, minima.T


def multichannel_waveform_envelope(data: np.ndarray, bins: int) -> _ChannelEnvelope:
    """Return an independent signed envelope for every source channel."""
    return tuple(_rounded_pairs(upper, lower) for upper, lower in zip(*_channel_extrema(data, bins)))


def packed_waveform_envelope(data: np.ndarray, bins: int) -> np.ndarray:
    # Do not allocate a Python tuple for every channel/bin during a scan.
    # float32 extrema scaled by 100000 are exact in float64 before rounding.
    peaks = np.stack(_channel_extrema(data, bins), axis=-1, dtype=np.float64)
    np.round(peaks, 5, out=peaks)
    peaks.setflags(write=False)
    return peaks


def downsample_multichannel_envelope(
    envelope: tuple[tuple[tuple[float, float], ...], ...], bins: int
) -> tuple[tuple[tuple[float, float], ...], ...]:
    """Reduce a multichannel min/max envelope without losing contained peaks."""
    array = np.asarray(envelope, dtype=np.float32)
    if array.ndim != 3 or array.shape[2] < 2 or array.shape[1] == 0 or bins <= 0:
        return ()
    target = min(int(bins), int(array.shape[1]))
    if target == array.shape[1]:
        return envelope
    edges = np.linspace(0, array.shape[1], target + 1, dtype=np.int64)
    maxima = np.maximum.reduceat(array[:, :, 0], edges[:-1], axis=1)
    minima = np.minimum.reduceat(array[:, :, 1], edges[:-1], axis=1)
    return tuple(_rounded_pairs(upper, lower) for upper, lower in zip(maxima, minima))


def stream_waveform_envelope(
    path: str | Path,
    bins: int = DETAIL_WAVEFORM_BINS,
    cancelled: Callable[[], bool] | None = None,
    wait_for_io: Callable[[], bool] | None = None,
) -> tuple[tuple[tuple[float, float], ...], ...]:
    """Use sequential blocks for the fast preview without retaining any audio."""
    envelope, *_ = stream_waveform_and_prefix(
        path, bins, prefix_seconds=0, cancelled=cancelled, wait_for_io=wait_for_io
    )
    return envelope


class _StreamPeaks:
    """Accumulate signed extrema for a frame grid, including partial boundary bins."""

    def __init__(self, frames: int, bins: int, channels: int):
        self.count = min(frames, bins)
        self.edges = _waveform_edges(frames, self.count)
        self.maxima = np.full((self.count, channels), -np.inf, dtype=np.float32)
        self.minima = np.full((self.count, channels), np.inf, dtype=np.float32)

    def add(self, block: np.ndarray, start: int) -> None:
        first = int(self.edges.searchsorted(start, side="right")) - 1
        stop = int(self.edges.searchsorted(start + len(block)))
        offsets = self.edges[first:stop] - start
        offsets[0] = 0
        for reduction, values in ((np.maximum, self.maxima), (np.minimum, self.minima)):
            target = values[first:stop]
            reduction(target, reduction.reduceat(block, offsets, axis=0), out=target)

    def envelope(self) -> tuple[tuple[tuple[float, float], ...], ...]:
        return tuple(_rounded_pairs(high, low) for high, low in zip(self.maxima.T, self.minima.T))


def short_cpu_clip(data: np.ndarray, sample_rate: int) -> bool:
    # Smaller than the first GPU admission threshold. Bound both IPC
    # directions, including the per-channel fast waveform returned to the UI.
    return (
        8_000 <= sample_rate <= 384_000 and 1 <= data.shape[1] <= 8
        and 0 < len(data) < 16_384 and data.nbytes <= SMALL_CLIP_BYTES
    )


def stream_waveform_and_prefix(
    path: str | Path,
    bins: int = DETAIL_WAVEFORM_BINS,
    *,
    prefix_seconds: float = 300.0,
    block_frames: int = 65_536,
    mono: bool = False,
    defer_short_mono: bool = False,
    list_peaks: list[tuple[float, float]] | None = None,
    on_block: Callable[[np.ndarray, int], None] | None = None,
    on_long_block: Callable[[np.ndarray, int, int], None] | None = None,
    on_open: Callable[[float], None] | None = None,
    on_layout: Callable[[int], None] | None = None,
    buffer_bytes: int = 0,
    cancelled: Callable[[], bool] | None = None,
    wait_for_io: Callable[[], bool] | None = None,
) -> tuple[tuple[tuple[tuple[float, float], ...], ...], np.ndarray, int, int, int, float]:
    """Read a feature prefix and optional full-file previews in one pass.

    If the prefix cannot hold the entire file, on_long_block receives every
    block, its starting frame and the total frame count, including the prefix.
    """
    if cancelled and cancelled():
        return (), np.empty((0, 1), dtype=np.float32), 0, 0, 0, 0.0
    if wait_for_io and not wait_for_io():
        return (), np.empty((0, 1), dtype=np.float32), 0, 0, 0, 0.0
    buffered_seconds = None
    source: str | Path | io.BytesIO = path
    if 0 < buffer_bytes <= NETWORK_BUFFER_BYTES:
        # On a high-latency share avoid a separate file-existence query and
        # decoder seeks. One extra byte detects growth without reading to EOF.
        started = time.perf_counter()
        with open(path, "rb", buffering=0) as handle:
            file_open_seconds = time.perf_counter() - started
            if (cancelled and cancelled()) or (wait_for_io and not wait_for_io()):
                return (), np.empty((0, 1), dtype=np.float32), 0, 0, 0, 0.0
            payload_started = time.perf_counter()
            payload = handle.read(buffer_bytes + 1)
        buffered_seconds = file_open_seconds + (time.perf_counter() - payload_started)
        if len(payload) != buffer_bytes:
            raise OSError("Audio size changed or network read was incomplete")
        source = io.BytesIO(payload)
    started = time.perf_counter()
    with sf.SoundFile(source) as stream:
        if on_open:
            on_open(file_open_seconds if buffered_seconds is not None else time.perf_counter() - started)
        frames = int(len(stream))
        sample_rate = int(stream.samplerate)
        channels = int(stream.channels)
        if on_layout and stream.format in ("WAVEX", "RF64"):
            on_layout(wave_channel_mask(stream))
        prefix_limit = min(frames, max(0, round(sample_rate * prefix_seconds)))
        count = min(max(0, int(bins)), frames)
        if cancelled and cancelled():
            return (), np.empty((0, channels), dtype=np.float32), sample_rate, frames, 0, 0.0
        # A short local clip is already retained in full. Reduce the mono
        # overview once, after closing the file, without streaming scratch arrays.
        direct_mono = mono and count > 0 and prefix_limit == frames and frames <= 262_144
        peaks = _StreamPeaks(frames, count, 1 if mono else channels) if count and not direct_mono else None
        # A long multichannel preview already visits every sample. Accumulate
        # the actual downmix here, never approximate it from channel extrema.
        overview = _StreamPeaks(frames, LIST_WAVEFORM_BINS, 1) if list_peaks is not None and count else None
        prefix = np.empty((prefix_limit, channels), dtype=np.float32)
        if prefix_limit == frames:
            on_long_block = None
        read_limit = frames if count or on_block or on_long_block else prefix_limit
        frame_position = 0
        bytes_read = 0
        read_seconds = 0.0

        while frame_position < read_limit:
            if cancelled and cancelled():
                return (), np.empty((0, channels), dtype=np.float32), sample_rate, frames, bytes_read, read_seconds
            if wait_for_io and not wait_for_io():
                return (), np.empty((0, channels), dtype=np.float32), sample_rate, frames, bytes_read, read_seconds
            end = min(frame_position + block_frames, read_limit)
            read_started = time.perf_counter()
            if frame_position < prefix_limit:
                block = stream.read(out=prefix[frame_position:end])
            else:
                block = stream.read(end - frame_position, dtype="float32", always_2d=True)
            read_seconds += time.perf_counter() - read_started
            if not len(block):
                if count or on_long_block:
                    raise OSError("Incomplete audio while reading the waveform")
                break
            bytes_read += int(block.nbytes)
            if cancelled and cancelled():
                return (), np.empty((0, channels), dtype=np.float32), sample_rate, frames, bytes_read, read_seconds

            if on_block:
                on_block(block, sample_rate)
            if on_long_block:
                on_long_block(block, frame_position, frames)
            if peaks:
                peaks.add(_mono_float32(block)[:, None] if mono else block, frame_position)
            if overview:
                overview.add(_mono_float32(block)[:, None], frame_position)
            frame_position += len(block)

        prefix = prefix[:frame_position]
        if overview and list_peaks is not None and frame_position == frames:
            list_peaks.extend(overview.envelope()[0])
    if buffered_seconds is not None:
        # The in-memory decoder competes with feature jobs for CPU. Only
        # measure the actual source open/read/close for network adaptation.
        read_seconds = buffered_seconds
    envelope: _ChannelEnvelope
    if direct_mono and not (defer_short_mono and short_cpu_clip(prefix, sample_rate)):
        envelope = (waveform_envelope(prefix, count),)
    else:
        envelope = peaks.envelope() if peaks else ()
    return envelope, prefix, sample_rate, frames, bytes_read, read_seconds


def analyze_short_clip(
    data: np.ndarray, sample_rate: int, channel_mask: int = 0,
) -> tuple[str, np.ndarray, AudioFeatureVector]:
    """Analyze one fully decoded CPU clip without touching the source or the library."""
    waveform = json.dumps(waveform_envelope(data, LIST_WAVEFORM_BINS))
    fast = packed_waveform_envelope(data, MAIN_FAST_WAVEFORM_BINS)
    return waveform, fast, compute_features(data, sample_rate, channel_mask=channel_mask)


def quick_audio_summary(
    path: str | Path,
    *,
    bins: int = LIST_WAVEFORM_BINS,
    exact_seconds: float = 10.0,
    sample_window_frames: int = 4096,
    head_seconds: float = 0.25,
    fast_bins: int = MAIN_FAST_WAVEFORM_BINS,
    detail_bins: int = 0,
    allow_random_sampling: bool = True,
    retain_analysis_data: bool = False,
    max_full_decode_bytes: int | None = None,
    packed_waveforms: bool = False,
) -> QuickAudioSummary:
    """Read enough audio for immediate browsing without decoding a long file."""
    with sf.SoundFile(path) as stream:
        sample_rate = int(stream.samplerate)
        channels = int(stream.channels)
        subtype = str(stream.subtype)
        frames = int(len(stream))
        duration = frames / sample_rate if sample_rate else 0.0
        head_frames = min(frames, max(1, round(sample_rate * head_seconds)))
        head = stream.read(head_frames, dtype="float32", always_2d=True)

        fast_waveform = None
        detail_waveform = None
        analysis_data = None
        estimated_decode_bytes = frames * channels * np.dtype(np.float32).itemsize
        within_decode_limit = max_full_decode_bytes is None or estimated_decode_bytes <= max_full_decode_bytes
        if frames == 0 or bins <= 0:
            waveform: tuple[tuple[float, float], ...] = ()
        elif duration <= exact_seconds and within_decode_limit:
            stream.seek(0)
            data = stream.read(dtype="float32", always_2d=True)
            waveform = waveform_envelope(data, bins)
            envelope = packed_waveform_envelope if packed_waveforms else multichannel_waveform_envelope
            if detail_bins > 0:
                detail_waveform = envelope(data, detail_bins)
            if fast_bins > 0 and detail_waveform is None:
                fast_waveform = envelope(data, fast_bins)
            if retain_analysis_data:
                analysis_data = data
        elif allow_random_sampling:
            window = min(frames, max(256, sample_window_frames))
            positions = np.linspace(0, max(0, frames - window), bins, dtype=np.int64)
            sampled = []
            for position in positions:
                stream.seek(int(position))
                data = stream.read(window, dtype="float32", always_2d=True)
                mono = np.mean(data, axis=1) if channels > 1 else data[:, 0]
                sampled.append((round(float(np.max(mono)), 5), round(float(np.min(mono)), 5)))
            waveform = tuple(sampled)
        else:
            waveform = ()

    return QuickAudioSummary(
        sample_rate,
        channels,
        frames,
        duration,
        subtype,
        waveform,
        fast_waveform,
        detail_waveform,
        head,
        analysis_data,
    )


FEATURE_WEIGHTS = {
    "brightness": 1.0,
    "noisiness": 1.0,
    "spectral_rolloff": 1.0,
    "spectral_flatness": 1.0,
    "zero_crossing_rate": 1.0,
    "transient_density": 0.8,
    "harmonicity": 0.8,
    "integrated_lufs": 0.5,
    "crest_factor_db": 0.5,
    "log_duration": 0.5,
}


def _mono_float64(data: np.ndarray) -> np.ndarray:
    array = np.asarray(data)
    if array.ndim == 2 and array.shape[1] == 1:
        array = array[:, 0].astype(np.float64)
    elif array.ndim == 2 and array.shape[1] == 2:
        array = np.add(array[:, 0], array[:, 1], dtype=np.float64)
        array *= 0.5
    elif array.ndim == 2:
        array = array.mean(axis=1, dtype=np.float64)
    else:
        array = np.asarray(array, dtype=np.float64)
    if array.ndim != 1:
        raise ValueError("Audio must be a one- or two-dimensional array.")
    return array if np.isfinite(array).all() else np.nan_to_num(array, copy=False)


# libsndfile SFC_GET_CHANNEL_MAP_INFO returns SF_CHANNEL_MAP_* identifiers.
# Translate to WAVE speaker bits without a second open or seek on the share.
_WAVE_SPEAKERS = (0, 4, 1, 2, 4, 1, 2, 4, 256, 16, 32, 8, 64, 128, 512, 1024,
                  2048, 4096, 8192, 16384, 32768, 65536, 131072)


def wave_channel_mask(stream: sf.SoundFile) -> int:
    if stream.format not in ("WAVEX", "RF64"):
        return 0
    try:
        mapping = sf._ffi.new("int[]", stream.channels)
        if not sf._snd.sf_command(stream._file, 0x1100, mapping, sf._ffi.sizeof(mapping)):
            return 0
        mask = 0
        for speaker in mapping:
            if not 0 < speaker < len(_WAVE_SPEAKERS):
                return 0
            mask |= _WAVE_SPEAKERS[speaker]
        return mask if mask.bit_count() == stream.channels else 0
    except (AttributeError, TypeError):
        # A soundfile build without the private libsndfile handle.
        return 0


@lru_cache(maxsize=64)
def loudness_weights(channels: int, channel_mask: int = 0) -> np.ndarray:
    """BS.1770 power gains in WAVE order. Treat unlabelled extra channels as full range."""
    if channel_mask <= 0 or channel_mask.bit_count() != channels:
        # Quad, 5.0, 5.1, 6.1 and 7.1, respectively.
        channel_mask = {4: 0x33, 5: 0x37, 6: 0x3F, 7: 0x70F, 8: 0x63F}.get(channels, 0)
    weights = np.ones(channels)
    for index in range(channels):
        speaker = channel_mask & -channel_mask
        channel_mask ^= speaker
        if speaker == 8:
            weights[index] = 0.0
        elif speaker in (16, 32, 256, 512, 1024):
            weights[index] = 1.41
    weights.flags.writeable = False
    return weights


def _biquad_coefficients(sample_rate: int, kind: str) -> tuple[np.ndarray, np.ndarray]:
    if kind == "shelf":
        frequency, quality = 1681.974450955533, 0.7071752369554196
    else:
        frequency, quality = 38.13547087602444, 0.5003270373238773
    k = math.tan(math.pi * frequency / sample_rate)
    k2, damping = k * k, k / quality
    a0 = 1 + damping + k2
    a = np.array([1, 2 * (k2 - 1) / a0, (1 - damping + k2) / a0])
    if kind == "shelf":
        high = 10 ** (3.99984385397 / 20)
        band = high ** 0.4996667741545416
        b = np.array([high + band * damping + k2, 2 * (k2 - high), high - band * damping + k2]) / a0
    else:
        b = np.array([1.0, -2.0, 1.0])
    return b, a


def _biquad(signal: np.ndarray, b: np.ndarray, a: np.ndarray) -> np.ndarray:
    output = np.empty_like(signal)
    x1 = x2 = y1 = y2 = 0.0
    for index, value in enumerate(signal):
        current = b[0] * value + b[1] * x1 + b[2] * x2 - a[1] * y1 - a[2] * y2
        output[index] = current
        x2, x1, y2, y1 = x1, value, y1, current
    return output


_K_TAPS = 4096
# Use the entire non-aliased span of each overlap-add transform. Keep the
# working set small even for sub-second clips and parallel analysis jobs.
_K_FFT = 32_768
_K_BLOCK = _K_FFT - _K_TAPS + 1
_analysis_scratch = threading.local()


def _k_block(sample_rate: int) -> int:
    # Preserve the filter's decay time at high rates. At most one previous
    # transform contributes to each sample on both CPU and OpenCL.
    return _K_FFT - min(16384, max(_K_TAPS, math.ceil(_K_TAPS * sample_rate / 48000))) + 1


def _work_buffer(size: int) -> np.ndarray:
    """Borrow float64 storage until the next analysis stage on this thread."""
    buffer = getattr(_analysis_scratch, "buffer", None)
    if buffer is None or len(buffer) < size:
        buffer = np.empty(size, dtype=np.float64)
        # Retain at most ~6 MiB per worker, enough for 96 kHz harmonicity.
        if size <= 3 * 262_144 + 4:
            _analysis_scratch.buffer = buffer
    return buffer[:size]


def _fft_buffers(size: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Borrow scratch for one transform pair. No returned data may escape the calculation."""
    bins = size // 2 + 1
    buffer = _work_buffer(size + 4 * bins)
    complex_data = buffer[size:].view(np.complex128)
    return buffer[:size], complex_data[:bins], complex_data[bins:]


def _build_k_response(sample_rate: int) -> np.ndarray:
    shelf_b, shelf_a = _biquad_coefficients(sample_rate, "shelf")
    high_b, high_a = _biquad_coefficients(sample_rate, "highpass")
    impulse = np.zeros(_K_FFT - _k_block(sample_rate) + 1, dtype=np.float64)
    impulse[0] = 1.0
    response = _biquad(_biquad(impulse, shelf_b, shelf_a), high_b, high_a)
    spectrum = np.fft.rfft(response, _K_FFT)
    spectrum.flags.writeable = False
    return spectrum


_k_responses: OrderedDict[int, np.ndarray] = OrderedDict()
_k_pending: dict[int, Future[np.ndarray]] = {}
_k_lock = threading.Lock()


def _k_response(sample_rate: int) -> np.ndarray:
    """Share one read-only spectrum per rate across CPU workers and OpenCL uploads."""
    # Keep active builds separate so LRU eviction cannot start a second build.
    # Neither FFTs nor waits hold the lock protecting the two mappings.
    with _k_lock:
        cached = _k_responses.get(sample_rate)
        if cached is not None:
            _k_responses.move_to_end(sample_rate)
            return cached
        pending = _k_pending.get(sample_rate)
        build = pending is None
        if pending is None:
            pending = _k_pending[sample_rate] = Future()
    if not build:
        return pending.result()

    try:
        spectrum = _build_k_response(sample_rate)
        with _k_lock:
            _k_responses[sample_rate] = spectrum
            if len(_k_responses) > 4:
                _k_responses.popitem(last=False)
    except BaseException as error:
        pending.set_exception(error)
        raise
    else:
        pending.set_result(spectrum)
        return spectrum
    finally:
        with _k_lock:
            del _k_pending[sample_rate]


def _k_weight(
    signal: np.ndarray, sample_rate: int, cancelled: Callable[[], bool] | None = None,
    tail: np.ndarray | None = None,
) -> np.ndarray:
    response_fft = _k_response(sample_rate)
    step = _k_block(sample_rate)
    output = np.zeros(len(signal) + (len(tail) if tail is not None else 0), dtype=np.float64)
    if tail is not None:
        output[: len(tail)] = tail
    block, spectrum, _ = _fft_buffers(_K_FFT)
    for start in range(0, len(signal), step):
        if cancelled and cancelled():
            raise CancelledError
        part = signal[start : start + step]
        block[: len(part)] = part
        block[len(part) :] = 0
        np.fft.rfft(block, out=spectrum)
        spectrum *= response_fft
        np.fft.irfft(spectrum, out=block)
        end = min(start + len(block), len(output))
        output[start:end] += block[: end - start]
    if tail is not None:
        tail[:] = output[len(signal) :]
    return output[: len(signal)]


def _streaming_k_filter(frames: int, channels: int, rate: int) -> bool:
    # These signals cannot use the single-upload GPU transform. Use the
    # same CPU filter in either device mode, even when GPU peaks are available.
    return frames * channels > MAX_TRANSFORM_SAMPLES or rate > 192000


def integrated_lufs(
    data: np.ndarray, sample_rate: int, *, channel_mask: int = 0,
    cancelled: Callable[[], bool] | None = None,
) -> float | None:
    array = np.asarray(data)
    if len(array) < round(sample_rate * 0.4):
        return None
    if array.ndim == 1:
        array = array[:, None]
    channels = array.shape[1]
    # Limit the streaming IIR output to ~4 MiB per slice. For smaller
    # clips, align cuts to the same overlap-add step as the GPU.
    if _streaming_k_filter(len(array), channels, sample_rate):
        chunk = max(1, min(65536, 524288 // channels))
    else:
        chunk = 8 * _k_block(sample_rate)
    blocks = (array[i : i + chunk] for i in range(0, len(array), chunk))
    return loudness_blocks(blocks, sample_rate, channels, channel_mask, frames=len(array), cancelled=cancelled)


def loudness_blocks(
    blocks: Iterable[np.ndarray], sample_rate: int, channels: int, channel_mask: int = 0, *,
    frames: int, cancelled: Callable[[], bool] | None = None,
) -> float | None:
    weights = loudness_weights(channels, channel_mask)
    block = max(1, round(sample_rate * 0.4))
    hop = max(1, round(sample_rate * 0.1))
    streaming = _streaming_k_filter(frames, channels, sample_rate)
    if streaming:
        from scipy.signal import sosfilt  # type: ignore[import-untyped]

        sos = np.array([np.concatenate(_biquad_coefficients(sample_rate, kind)) for kind in ("shelf", "highpass")])
        state = np.zeros((2, 2, channels))
    else:
        tails = np.zeros((channels, _K_FFT - _k_block(sample_rate)))
    remainder = np.empty(0)
    gates = []
    for data in blocks:
        if cancelled and cancelled():
            raise CancelledError
        if not len(data):
            continue
        if streaming:
            filtered, state = sosfilt(sos, data, axis=0, zi=state)
            np.square(filtered, out=filtered)
            power = np.concatenate((remainder, filtered @ weights))
        else:
            power = np.zeros(len(remainder) + len(data))
            power[: len(remainder)] = remainder
            for index, weight in enumerate(weights):
                if not weight:
                    continue
                filtered = _k_weight(data[:, index], sample_rate, cancelled, tails[index])
                np.square(filtered, out=filtered)
                if weight != 1:
                    filtered *= weight
                power[len(remainder) :] += filtered
        if len(power) < block:
            remainder = power
            continue
        energies = np.lib.stride_tricks.sliding_window_view(power, block)[::hop].mean(axis=1)
        gates.append(energies)
        remainder = power[len(energies) * hop :]
    return gated_loudness(np.concatenate(gates)) if gates else None


def gated_loudness(
    energies: np.ndarray, *, on_boundary: Callable[[], float | None] | None = None
) -> float | None:
    values = energies[energies > 0]
    if not len(values):
        return None
    loudness = -0.691 + 10 * np.log10(values)
    if on_boundary and np.any(np.abs(loudness + 70) <= 1e-8):
        return on_boundary()
    absolute = values[loudness > -70]
    if not len(absolute):
        return None
    relative_threshold = -0.691 + 10 * np.log10(np.mean(absolute)) - 10
    if on_boundary and np.any(np.abs(loudness - relative_threshold) <= 1e-8):
        return on_boundary()
    gated = values[(loudness > -70) & (loudness > relative_threshold)]
    if not len(gated):
        return None
    return float(-0.691 + 10 * np.log10(np.mean(gated)))


_PEAK_RADIUS = 12


@lru_cache(maxsize=1)
def _peak_kernels() -> tuple[np.ndarray, ...]:
    taps = np.arange(-_PEAK_RADIUS, _PEAK_RADIUS + 1, dtype=np.float64)
    window = np.hanning(len(taps))
    kernels = []
    for phase in (0.25, 0.5, 0.75):
        kernel = np.sinc(taps - phase) * window
        kernel /= np.sum(kernel)
        kernel.flags.writeable = False
        kernels.append(kernel)
    return tuple(kernels)


@lru_cache(maxsize=1)
def _peak_gain_bound() -> float:
    # The input may have either sign at every tap.
    return max(float(np.abs(k).sum()) for k in _peak_kernels()) * (1 + 1e-12)


@lru_cache(maxsize=2)
def _peak_matrix(single: bool) -> np.ndarray:
    matrix = np.stack(_peak_kernels())[:, ::-1].astype(np.float32 if single else np.float64)
    matrix.flags.writeable = False
    return matrix


def _interpolated_peak(channel: np.ndarray, lo: int, hi: int) -> float:
    """Evaluate exactly [lo, hi), with zero extension only at the file edges."""
    # Keep the signal at least as long as the kernel on a one-frame
    # tail so np.convolve never swaps its inputs for just that tile.
    left = max(0, min(lo - _PEAK_RADIUS, len(channel) - (2 * _PEAK_RADIUS + 1)))
    right = max(hi + _PEAK_RADIUS, left + 2 * _PEAK_RADIUS + 1)
    part = np.ascontiguousarray(channel[left:right], dtype=np.float64)
    start = lo - left + _PEAK_RADIUS
    stop = start + hi - lo
    peak = 0.0
    for kernel in _peak_kernels():
        values = np.convolve(part, kernel, mode="full")[start:stop]
        peak = max(peak, float(np.abs(values).max()))
    return peak


def _screen_channels(data: np.ndarray, lo: int, hi: int, peak: float) -> float:
    """Screen all signed channels together and verify only contenders in float64."""
    width = 256
    radius = _PEAK_RADIUS
    channels = data.shape[1]
    samples = (hi - lo + width - 1) // width * width
    size = channels * (4 * samples + 2 * radius)
    single = data.dtype == np.float32 and 1e-25 < peak < 1e30
    buffer = _work_buffer(size // 2).view(np.float32) if single else _work_buffer(size)
    source = buffer[: channels * (samples + 2 * radius)].reshape(channels, -1)
    estimates = buffer[source.size :].reshape(channels, -1, 3, width)
    start = max(0, lo - radius)
    end = min(len(data), hi + radius)
    offset = start - lo + radius
    source[:, :offset] = 0
    source[:, offset : offset + end - start] = data[start:end].T
    source[:, offset + end - start :] = 0
    windows = np.lib.stride_tricks.sliding_window_view(source, 2 * radius + 1, axis=1)
    tiles = windows.reshape(channels, -1, width, windows.shape[-1]).swapaxes(2, 3)
    np.matmul(_peak_matrix(single), tiles, out=estimates)
    if hi - lo < samples:
        estimates[:, -1, :, hi - lo - samples :] = 0
    np.abs(estimates, out=estimates)
    maxima = estimates.max(axis=(2, 3))
    # For float32, two 25-tap dot products plus rounded coefficients
    # differ by < 2 * 26 * 2^-24 * sum(abs(taps)) times the sample peak.
    # Screen only. All surviving samples use the same float64 convolution.
    limit = max(peak, float(maxima.max())) - peak * (2e-5 if single else 1e-12)
    for ch, row in enumerate(maxima):
        hits = np.flatnonzero(row >= limit)
        if hits.size:
            first, last = lo + int(hits[0]) * width, lo + (int(hits[-1]) + 1) * width
            peak = max(peak, _interpolated_peak(data[:, ch], first, min(last, hi)))
    return peak


def _true_peak(
    data: np.ndarray, cancelled: Callable[[], bool] | None = None, *,
    first_frame: int = 0, last_frame: int | None = None,
) -> float:
    array = np.asarray(data)
    if array.ndim == 1:
        array = array[:, None]
    peak = 0.0
    # Keep the three phase estimates in a small working set even at 7.1.
    channels = array.shape[1]
    block = 65_536 if channels <= 2 else max(4096, 65_536 // channels)
    stop = len(array) if last_frame is None else last_frame
    for start in range(first_frame, stop, block):
        if cancelled and cancelled():
            raise CancelledError
        left = max(0, start - _PEAK_RADIUS)
        part = array[left : start + block + _PEAK_RADIUS]
        absolute = np.abs(part, dtype=np.float32 if part.dtype == np.float32 else np.float64)
        block_peak = float(absolute.max())
        if not math.isfinite(block_peak):
            return block_peak
        peak = max(peak, block_peak)
        if not peak or block_peak < peak / _peak_gain_bound():
            continue
        lo, hi = start, min(stop, start + block)
        if len(part) >= 4096:
            # A sample below this bound cannot win outside a louder sample's halo.
            candidates = absolute.ravel() >= peak / _peak_gain_bound()
            first = int(candidates.argmax()) // array.shape[1]
            last = len(part) - int(candidates[::-1].argmax()) // array.shape[1]
            lo = max(lo, left + first - _PEAK_RADIUS)
            hi = min(hi, left + last + _PEAK_RADIUS)
        if hi - lo >= 4096:
            peak = _screen_channels(array, lo, hi, peak)
        elif hi > lo:
            for channel in array.T:
                peak = max(peak, _interpolated_peak(channel, lo, hi))
    return peak


def verify_peak_tiles(data: np.ndarray, maxima: np.ndarray, width: int) -> float | None:
    """Recompute shortlisted sample and intersample peaks in the original CPU precision."""
    if maxima.shape != ((len(data) + width - 1) // width,):
        return None
    best = float(maxima.max())
    if not math.isfinite(best) or best < 1e-22:
        return None
    tolerance = best * 1e-12
    hits = np.flatnonzero(maxima >= best - tolerance)
    if len(hits) > 8:
        return None
    peak = 0.0
    for tile in hits:
        start = int(tile) * width
        end = min(len(data), start + width)
        peak = max(peak, float(np.abs(data[start:end]).max()))
        for channel in data.T:
            peak = max(peak, _interpolated_peak(channel, start, end))
    return peak if abs(peak - best) <= tolerance else None


@lru_cache(maxsize=4)
def _spectral_window(size: int) -> np.ndarray:
    window = np.hanning(size)
    window.flags.writeable = False
    return window


@dataclass(frozen=True, slots=True)
class FeatureTransforms:
    """Double-precision reductions for a complete decoded prefix."""

    magnitude_sum: np.ndarray
    autocorrelation: np.ndarray
    energies: np.ndarray


def compute_features(
    data: np.ndarray,
    sample_rate: int,
    *,
    channel_mask: int = 0,
    cancelled: Callable[[], bool] | None = None,
    peak_result: Callable[[], float | None] | None = None,
    transform_result: Callable[[], FeatureTransforms | None] | None = None,
) -> AudioFeatureVector:
    if cancelled and cancelled():
        raise CancelledError
    mono = _mono_float64(data)
    if data.ndim == 2 and data.shape[1] == 2 and len(mono):
        # A nearly cancelled stereo sum has no useful spectral information.
        # Only for severe cancellation, analyze the stronger channel instead.
        power = np.einsum("ij,ij->j", data, data, dtype=np.float64)
        channel = int(np.argmax(power))
        if np.einsum("i,i->", mono, mono) < 0.01 * power[channel]:
            mono = _mono_float64(data[:, channel])
            transform_result = None  # GPU transforms were made for the original sum.
    if not len(mono):
        return AudioFeatureVector(-120.0, -120.0, None, None, None, None, None, None, None, None, None, None, None)
    if len(mono) > 1_048_576:
        energy = sum(float(np.square(mono[i : i + 262144]).sum()) for i in range(0, len(mono), 262144))
        rms = math.sqrt(energy / len(mono))
    else:
        rms = float(np.sqrt(np.mean(mono * mono)))
    peak = float(max(abs(mono.min()), abs(mono.max())))
    rms_db = 20 * np.log10(max(rms, 1e-12))
    peak_db = 20 * np.log10(max(peak, 1e-12))
    true_peak = _true_peak(data, cancelled) if peak_result is None else None
    signs = np.signbit(mono)
    zcr = float(np.mean(signs[1:] != signs[:-1])) if len(mono) > 1 else 0.0
    del signs
    duration = len(mono) / sample_rate
    transforms = transform_result() if transform_result else None

    frame_size = min(2048, 2 ** int(np.floor(np.log2(max(2, len(mono))))))
    hop = max(1, frame_size // 2)
    magnitude = transforms.magnitude_sum if transforms else np.zeros(frame_size // 2 + 1, dtype=np.float64)
    frame_rms = np.empty(0, dtype=np.float64)
    if frame_size >= 256:
        frames = np.lib.stride_tricks.sliding_window_view(mono, frame_size)[::hop]
        frame_rms = np.empty(len(frames), dtype=np.float64)
        capacity = min(32, len(frames))
        bins = len(magnitude)
        if transforms is None:
            window = _spectral_window(frame_size)
            buffer = _work_buffer(capacity * (frame_size + 3 * bins))
            work = buffer[: capacity * frame_size].reshape(capacity, frame_size)
            transformed = buffer[work.size : -capacity * bins].view(np.complex128).reshape(capacity, bins)
            spectra = buffer[-capacity * bins :].reshape(capacity, bins)
        else:
            # Keep the original RMS reduction and transient decisions.
            work = _work_buffer(capacity * frame_size).reshape(capacity, frame_size)
        for start in range(0, len(frames), capacity):
            if cancelled and cancelled():
                raise CancelledError
            batch = frames[start : start + capacity]
            count = len(batch)
            if transforms is None:
                np.multiply(batch, window, out=work[:count])
                np.fft.rfft(work[:count], axis=1, out=transformed[:count])
                np.abs(transformed[:count], out=spectra[:count])
                magnitude += spectra[:count].sum(axis=0)
            np.square(batch, out=work[:count])
            frame_rms[start : start + count] = np.sqrt(work[:count].mean(axis=1))
    brightness: float | None
    rolloff: float | None
    flatness: float | None
    noisiness: float | None
    if len(frame_rms):
        magnitude = magnitude / len(frame_rms)
        frequencies = np.fft.rfftfreq(frame_size, 1 / sample_rate)
        total = float(np.sum(magnitude))
        centroid = float(np.sum(frequencies * magnitude) / total) if total else 0.0
        # A fixed scale preserves the original 48 kHz calibration across sample rates.
        brightness = float(np.clip(centroid / 24000, 0, 1) * 100)
        power = magnitude * magnitude
        cumulative = np.cumsum(power)
        rolloff_index = int(np.searchsorted(cumulative, 0.85 * cumulative[-1])) if cumulative[-1] else 0
        rolloff = float(frequencies[min(rolloff_index, len(frequencies) - 1)])
        flatness = float(np.exp(np.mean(np.log(magnitude + 1e-12))) / (np.mean(magnitude) + 1e-12))
        distribution = power / max(float(np.sum(power)), 1e-20)
        entropy = -float(np.sum(distribution * np.log2(distribution + 1e-20))) / np.log2(len(distribution))
        noisiness = float(np.clip(entropy, 0, 1) * 100)
    else:
        brightness = rolloff = flatness = noisiness = None

    harmonicity: float | None = None
    harmonic_part = mono[: min(len(mono), sample_rate)]
    if len(harmonic_part) >= 256 and np.max(np.abs(harmonic_part)) > 1e-8:
        if transforms is not None:
            autocorrelation = transforms.autocorrelation
        else:
            fft_size = 1 << (2 * len(harmonic_part) - 1).bit_length()
            padded, spectrum, conjugate = _fft_buffers(fft_size)
            padded[: len(harmonic_part)] = harmonic_part
            padded[len(harmonic_part) :] = 0
            np.fft.rfft(padded, out=spectrum)
            np.conj(spectrum, out=conjugate)
            spectrum *= conjugate
            autocorrelation = np.fft.irfft(spectrum, out=padded)[: len(harmonic_part)]
        if autocorrelation[0] > 0:
            lo, hi = max(1, sample_rate // 2000), min(len(harmonic_part), sample_rate // 50)
            if hi > lo:
                harmonicity = float(np.clip(np.max(autocorrelation[lo:hi]) / autocorrelation[0], 0, 1) * 100)

    transient_density: float | None = None
    if len(frame_rms) >= 3 and duration > 0:
        flux = np.maximum(0, np.diff(frame_rms))
        median = np.median(flux)
        threshold = median + 3 * np.median(np.abs(flux - median))
        transient_density = float(np.count_nonzero(flux > max(threshold, 1e-8)) / duration)

    # Let the accelerator run in parallel with spectral and loudness work.
    if transforms is None:
        loudness = integrated_lufs(data, sample_rate, channel_mask=channel_mask, cancelled=cancelled)
    else:
        energies = transforms.energies
        if energies.ndim == 2:
            energies = energies @ loudness_weights(energies.shape[1], channel_mask)
        loudness = gated_loudness(
            energies, on_boundary=lambda: integrated_lufs(
                data, sample_rate, channel_mask=channel_mask, cancelled=cancelled
            ),
        )
    if true_peak is None and peak_result is not None:
        if cancelled and cancelled():
            raise CancelledError
        true_peak = peak_result()
    if true_peak is None:
        true_peak = _true_peak(data, cancelled)
    true_peak_db = 20 * np.log10(max(true_peak, 1e-12))
    if true_peak <= 1e-12:
        return AudioFeatureVector(float(rms_db), float(peak_db), None, None, None, loudness,
                                  float(true_peak_db), None, None, None, None, None, float(np.log1p(duration)))
    crest = true_peak_db - rms_db
    # Canonicalize only FFT-derived scalars. Recompute values next to a
    # rounding boundary on the CPU, just as for gate and rolloff decisions.
    reduced = (brightness, harmonicity, noisiness, loudness, flatness)
    rounded = tuple(None if v is None else round(float(v), 9) for v in reduced)
    if transforms is not None and any(
        a is not None and b is not None and abs(a - b) >= 4.98e-10
        for a, b in zip(reduced, rounded, strict=True)
    ):
        return compute_features(
            data, sample_rate, cancelled=cancelled, channel_mask=channel_mask, peak_result=lambda: true_peak
        )
    brightness, harmonicity, noisiness, loudness, flatness = rounded
    return AudioFeatureVector(
        float(rms_db),
        float(peak_db),
        brightness,
        harmonicity,
        noisiness,
        loudness,
        float(true_peak_db),
        float(crest),
        rolloff,
        flatness,
        zcr,
        transient_density,
        float(np.log1p(duration)),
    )


def robust_statistics(vectors: list[AudioFeatureVector]) -> RobustStatistics:
    values: dict[str, list[float]] = {}
    for vector in vectors:
        for name, value in vector.valid_values().items():
            values.setdefault(name, []).append(value)
    median: dict[str, float] = {}
    iqr: dict[str, float] = {}
    for name, column in values.items():
        array = np.asarray(column)
        median[name] = float(np.median(array))
        spread = float(np.percentile(array, 75) - np.percentile(array, 25))
        iqr[name] = spread if spread > 1e-9 else 1.0
    return RobustStatistics(median, iqr)


def similarity_distance(
    left: AudioFeatureVector,
    right: AudioFeatureVector,
    statistics: RobustStatistics,
    weights: Mapping[str, float] | None = None,
) -> float:
    if left == right:
        return 0.0
    a, b = left.valid_values(), right.valid_values()
    common = [name for name in FEATURE_WEIGHTS if name in a and name in b and name in statistics.median]
    if len(common) < 5:
        return math.inf
    weighted = 0.0
    total_weight = 0.0
    for name in common:
        weight = (weights or FEATURE_WEIGHTS).get(name, FEATURE_WEIGHTS[name])
        difference = (a[name] - b[name]) / statistics.iqr.get(name, 1.0)
        weighted += weight * difference * difference
        total_weight += weight
    return math.sqrt(weighted / total_weight) if total_weight else math.inf
