"""Streaming automation for the shared layer bus. All positions are output frames."""
from functools import lru_cache
from importlib import import_module
from threading import Event

import numpy as np

from soundexplorer_core.layers import play_rates

_PHASES = 512
_warming = Event()


def warm_filters():
    _warming.set()
    try:
        import_module("scipy.signal")
    finally:
        _warming.clear()


def _lowpass(block, pole, state):
    if not _warming.is_set():
        from scipy.signal import lfilter

        return lfilter([1 - pole], [1, -pole], block, axis=0, zi=state)

    # A cold Play can beat the background import. Run exactly the same first-order
    # recurrence in float64 until lfilter is available, including its delay state.
    low = np.multiply(block, 1 - pole, dtype=np.float64).tolist()
    left, right = state[0].tolist()
    decay = float(pole)
    for frame in low:
        frame[0] += left
        frame[1] += right
        left = decay * frame[0]
        right = decay * frame[1]
    return np.asarray(low), np.array([[left, right]])


@lru_cache(maxsize=32)
def _filters(band):
    """Share interpolation kernels across all voices. Round bandwidth down to avoid aliasing."""
    distance = np.arange(_PHASES)[:, None] / _PHASES - np.arange(-11, 13)
    kernel = np.sinc(distance * (band / 32)) * np.sinc(distance / 12)
    return (kernel / kernel.sum(axis=1, keepdims=True)).astype(np.float32)


def _values(values, t):
    return np.interp(t, np.linspace(0., 1., len(values)), values)


class _Window:
    """Retain only the neighbourhood needed by the current grain or rate block."""
    def __init__(self, blocks):
        self.blocks = iter(blocks)
        self.data = np.empty((0, 2), np.float32)
        self.start = 0

    def read(self, positions, keep, ratio):
        # Windowed sinc interpolation with a lower cutoff when reading faster than real time.
        first = max(0, int(keep) - 12)
        last = int(positions[-1]) + 14
        while self.start + len(self.data) < last:
            chunk = next(self.blocks, None)
            if chunk is None:
                break
            self.data = np.concatenate((self.data, chunk))
        drop = min(len(self.data), max(0, first - self.start))
        self.data = self.data[drop:]
        self.start += drop
        if not len(self.data) or positions[0] >= self.start + len(self.data) + 11:
            return np.zeros((len(positions), 2), np.float32)
        # Quantize the fractional delay only, never the accumulating read position.
        base, phase = np.divmod(np.rint((positions - self.start) * _PHASES).astype(np.int64), _PHASES)
        first = max(0, int(base[0]) - 11)
        stop = min(len(self.data), int(base[-1]) + 13)
        left = max(0, 11 - int(base[0]))
        right = max(0, int(base[-1]) + 13 - stop)
        data = self.data[first:stop]
        if left or right:
            data = np.pad(data, ((left, right), (0, 0)))
        windows = np.lib.stride_tricks.sliding_window_view(data, 24, axis=0)
        if np.isscalar(ratio):
            kernel = _filters(max(1, min(32, int(32 / ratio))))[phase]
        else:
            # A fast section should not attenuate the treble throughout a slow section.
            bands = np.clip(32 / ratio, 1, 32).astype(np.int32)
            kernel = np.empty((len(phase), 24), np.float32)
            for band in np.unique(bands):
                mask = bands == band
                kernel[mask] = _filters(int(band))[phase[mask]]
        return np.einsum("ijk,ik->ij", windows[base - base[0]], kernel)


def _varispeed(blocks, frames, rates, cancelled):
    reader = _Window(blocks)
    knots = np.asarray(rates)
    area = np.r_[0., np.cumsum((knots[:-1] + knots[1:]) / 2)]
    span = frames / (len(rates) - 1)
    for start in range(0, frames, 2048):
        if cancelled():
            raise InterruptedError
        t = np.arange(start, min(start + 2048, frames)) / span
        k = t.astype(np.int64).clip(0, len(knots) - 2)
        u = t - k
        positions = span * (area[k] + u * (knots[k] + .5 * u * (knots[k + 1] - knots[k])))
        yield reader.read(positions, positions[0], knots[k] + u * (knots[k + 1] - knots[k]))


def _pitch_shift(blocks, frames, pitches, rate, cancelled):
    """Duration-preserving, stereo-linked overlap-add with waveform similarity alignment."""
    from scipy.signal import correlate

    reader = _Window(blocks)
    hop = max(64, round(rate * .016))
    search = round(rate * .006)
    weight = np.sin(np.linspace(0, np.pi / 2, hop))[:, None].astype(np.float32) ** 2
    previous = None
    for start in range(0, frames, hop):
        if cancelled():
            raise InterruptedError
        ratio = 2 ** (_values(pitches, start / max(1, frames - 1)) / 12)
        margin = min(search, int(start / ratio))
        positions = start + (np.arange(2 * hop + 2 * margin) - margin) * ratio
        region = reader.read(positions, max(0, start - 4 * search), ratio)
        offset = margin
        if previous is not None:
            # Choose one lag for both channels, including opposite-polarity stereo.
            score = sum(correlate(region[:hop + 2 * margin, ch], previous[:, ch], mode="valid", method="fft")
                        for ch in (0, 1))
            power = np.r_[0., np.cumsum(np.sum(region[:hop + 2 * margin] ** 2, axis=1), dtype=np.float64)]
            score /= np.sqrt(np.maximum(1e-12, power[hop:] - power[:-hop]))
            score -= abs(np.arange(len(score)) - margin) * (.01 * np.max(abs(score)) / max(1, margin))
            if np.max(score) > 0:
                offset = int(np.argmax(score))
        grain = region[offset:offset + 2 * hop]
        head = grain[:hop] if previous is None else previous * (1 - weight) + grain[:hop] * weight
        yield head[:frames - start]
        previous = grain[hop:]


def automate(blocks, item, frames, rate, cancelled):
    """Envelopes are relative to the Clip's own EQ, gain and position."""
    curves = item["curves"]
    rates = play_rates(item)
    if len(rates) > 1:
        blocks = _varispeed(blocks, frames, rates, cancelled)
    elif item.get("pitch_mode") == "Pitch Shift" and any(curves.get("pitch", ())):
        blocks = _pitch_shift(blocks, frames, curves["pitch"], rate, cancelled)
    if "tone" in curves:
        # A complementary low/high split forms a moving high shelf around 1.2 kHz.
        pole = np.exp(-2 * np.pi * 1200 / rate)
        state = np.zeros((1, 2))
    cursor = 0
    for block in blocks:
        t = np.arange(cursor, cursor + len(block)) / max(1, frames - 1)
        cursor += len(block)
        if "tone" in curves:
            low, state = _lowpass(block, pole, state)
            block = low + (block - low) * 10 ** (_values(curves["tone"], t)[:, None] / 20)
        if "gain" in curves:
            block = block * 10 ** (_values(curves["gain"], t)[:, None] / 20)
        if "pan" in curves:
            pan = np.clip((item["pan"] + _values(curves["pan"], t)) / 100, -1, 1)
            block = block * np.minimum(1, np.column_stack((1 - pan, 1 + pan)))
        yield block.astype(np.float32, copy=False)
