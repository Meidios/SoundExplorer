"""Rank coarse envelope windows, then refine one pair of cuts for every channel."""
from __future__ import annotations

import heapq
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import soundfile as sf  # type: ignore[import-untyped]

from .events import _envelope, _segments
from .loops import Loop, check_source, read_frames
from .source_identity import SourceIdentity, same_file_version
from .studio import validate_take


@dataclass(frozen=True)
class Seam:
    score: float
    periodic: bool
    crossing: bool
    jump: float
    slope: float
    correlation: float
    energy_db: float
    spectrum: float
    transient: float


@dataclass(frozen=True)
class Candidate:
    loop: Loop
    seam: Seam


def _period(data: np.ndarray, rate: int) -> int:
    # Avoid summing channels: opposite-polarity stereo can be strongly periodic.
    x = data - data.mean(axis=0)
    size = len(x)
    low = max(2, rate // 3500)
    if size < 4 * low:
        return 0
    n = 1 << (2 * size - 1).bit_length()
    spectrum = np.fft.rfft(x, n=n, axis=0)
    power = (abs(spectrum) ** 2).sum(axis=1)
    corr = np.fft.irfft(power, n=n)[:size // 2]
    if corr[0] < 1e-12:
        return 0
    corr /= corr[0] * (1 - np.arange(len(corr)) / size)
    peaks = np.flatnonzero((corr[1:-1] > corr[:-2]) & (corr[1:-1] >= corr[2:])) + 1
    peaks = peaks[(peaks >= low) & (corr[peaks] > 0.72)]
    return int(peaks[0]) if len(peaks) else 0


def assess(reader: Any, loop: Loop) -> Seam:
    """Raw splice diagnostics. The most problematic active channel influences each metric."""
    rate = reader.samplerate
    width = min(loop.frames, max(8, round(rate * 0.12)), 24576)
    head = read_frames(reader, loop.start, width).astype(np.float64)
    tail = read_frames(reader, loop.end - width, width).astype(np.float64)
    period = _period(head, rate)
    size = min(width, max(8, rate // 40, 2 * period))
    a, b = tail[-size:], head[:size]
    rms_a, rms_b = (np.sqrt(np.mean(samples ** 2, axis=0)) for samples in (a, b))
    level = np.maximum(np.maximum(rms_a, rms_b), 1e-8)
    active = level > 1e-7
    if not active.any():
        return Seam(0, False, False, 0, 0, 0, 0, 0, 0)
    step = b[0] - a[-1]
    previous = a[-1] - a[max(0, size - 2)]
    following = b[min(size - 1, 1)] - b[0]
    jump = float(np.max(np.abs(step)))
    slope = float(np.max(np.abs(previous - following) / level))
    error = float(np.max(np.abs(step - (previous + following) / 2) / level))
    crossing = bool(np.all((a[-1] * b[0] <= 0) | (np.maximum(abs(a[-1]), abs(b[0])) < 0.04 * level) | ~active))
    energy = float(np.max(np.abs(20 * np.log10((rms_a + 1e-8) / (rms_b + 1e-8)))))
    taper = np.hanning(size)[:, None]
    sa, sb = (abs(np.fft.rfft(x * taper, axis=0)) for x in (a, b))
    distance = float(np.max(np.sum(abs(sa - sb), axis=0) / (np.sum(sa + sb, axis=0) + 1e-10)))
    peak = np.maximum(np.max(abs(a), axis=0), np.max(abs(b), axis=0))
    transient = float(np.max(peak / level))
    # With overlap compare actual superposed samples. Without it, compare whole periods.
    span = min(loop.fade, size) if loop.fade else (period or size)
    x = read_frames(reader, loop.end - loop.fade, span).astype(np.float64) if loop.fade else a[-span:]
    y = b[:span]
    norm = np.sqrt(np.sum(x * x, axis=0) * np.sum(y * y, axis=0))
    correlation = float(np.min((np.sum(x * y, axis=0) / np.maximum(norm, 1e-14))[active]))
    penalty = (0.22 * min(1, energy / 9) + 0.18 * distance + 0.14 * min(1, max(0, transient - 3) / 5)
               + 0.12 * min(1, slope / 2) + 0.16 * min(1, error) + 0.04 * min(1, float(np.max(abs(step) / level)))
               + (0.36 if period else 0.04) * (1 - correlation) / 2)
    return Seam(round(max(0, 100 * (1 - penalty)), 1), bool(period), crossing, jump, slope,
                correlation, energy, distance, transient)


def _refine(reader: Any, loop: Loop, lo: int, hi: int, exact: bool, minimum: int) -> Loop:
    rate = reader.samplerate
    radius = min(loop.frames // 5, round(rate * 0.025), 8192)
    if not radius or loop.frames < 4:
        return loop
    start, end = loop.start, loop.end
    # Prefer matching phase in the overlap. A free end can move by up to 25 ms.
    if not exact:
        low = max(start + loop.fade + minimum, end - radius)
        high = min(hi, end + radius)
        if low < high:
            if loop.fade:
                width = min(loop.fade, 4096)
                center = (loop.fade - width) // 2
                offsets = np.linspace(0, width - 1, min(16, width), dtype=int)
                head = read_frames(reader, start + center, width)[offsets]
                tail = read_frames(reader, low - loop.fade + center, high - low + width)
                cost = np.zeros(high - low + 1)
                for offset, sample in zip(offsets, head, strict=True):
                    cost += np.mean((tail[offset:offset + len(cost)] - sample) ** 2, axis=1)
            else:
                head = read_frames(reader, start, 2)
                tail = read_frames(reader, low - 2, high - low + 2)
                delta = tail[1:] - tail[:-1]
                cost = np.mean((tail[1:] + delta - head[0]) ** 2 + (delta - (head[1] - head[0])) ** 2, axis=1)
            end = low + int(np.argmin(cost + np.mean(cost) * 0.003 * abs(np.arange(low, high + 1) - end) / radius))
    lower = max(-radius, lo - start)
    upper = min(radius, hi - end)
    count = upper - lower + 1
    a = read_frames(reader, start + lower, count + 1)
    b = read_frames(reader, end + lower - 2, count + 1)
    scale = np.maximum(1e-7, np.sqrt(np.mean(a ** 2 + b ** 2, axis=0)))
    slope = (a[1:] - a[:-1]) - (b[1:] - b[:-1])
    gap = a[:-1] - b[1:] - (a[1:] - a[:-1] + b[1:] - b[:-1]) / 2
    cost = (abs(gap) + abs(slope) + 0.32 * (abs(a[:-1]) + abs(b[1:]))) / scale
    shift = lower + int(np.argmin(np.max(cost, axis=1) + 0.002 * abs(np.arange(lower, upper + 1)) / radius))
    return replace(loop, start=start + shift, end=end + shift)


def candidates(take: dict, source: SourceIdentity, target: int, fade: int, curve: str,
               limit: int, exact: bool, check: Callable[[], None], *, auto: bool = False,
               interchangeable: bool = False) -> list[Candidate]:
    path = Path(take["path"])
    stat = path.stat()
    check_source(source, stat)
    lo, hi = take["start"], take["end"]
    width = target + fade
    minimum = max(4, 2 * fade if interchangeable else fade)
    initial = Loop(lo, lo + width, fade, curve)
    initial.validate(lo, hi)
    if target < 4 or not 1 <= limit <= 32:
        raise ValueError("Use at least 4 output frames and 1 to 32 candidates.")
    results = {}
    with sf.SoundFile(path) as reader:
        validate_take(take, reader)
        rate = reader.samplerate
        hop = max(1, round(rate * 0.002))
        env, _ = _envelope(reader, lo, hi, hop, check)
        # Search several durations against one envelope, never reread the entire recording per duration.
        widths = {width}
        if auto and not exact:
            widths.update(round((hi - lo) * part) for part in (0.33, 0.5, 0.67, 0.85))
        for size in sorted(widths):
            if size - fade < minimum:
                continue
            opts = SimpleNamespace(mode="continuous", threshold_db=-110, min_gap_ms=0, window_sec=size / rate)
            starts: set[int] = set()
            for mode in ("continuous", "loop_candidate"):
                opts.mode = mode
                top = heapq.nlargest(limit * 3, _segments(env, opts, rate, hop, check), key=lambda row: row[2])
                starts.update(min(hi - size, lo + i * hop) for i, _, _ in top)
            if not starts:
                continue
            starts.update(int(x) for x in np.linspace(lo, hi - size, 2 * limit + 1))
            for start in sorted(starts):
                check()
                loop = _refine(reader, Loop(start, start + size, fade, curve), lo, hi, exact, minimum)
                if loop not in results:
                    seam = assess(reader, loop)
                    if seam.score > 0:
                        results[loop] = Candidate(loop, seam)
    if not same_file_version(stat, path.stat()):
        raise ValueError("Source changed during loop search.")
    ranked = sorted(results.values(), key=lambda item: -item.seam.score)
    chosen: list[Candidate] = []
    spread = hi - lo - (min(widths) if auto else width)
    for spacing in (max(1, min(target // 3, spread // max(1, limit - 1))), 1):
        for candidate in ranked:
            if all(abs(candidate.loop.start - prev.loop.start) >= spacing for prev in chosen):
                chosen.append(candidate)
                if len(chosen) == limit:
                    return chosen
    return chosen
