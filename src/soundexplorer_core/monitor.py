"""Audition-only gain, channel routing and threshold seeking."""
from dataclasses import dataclass

import numpy as np

from .analysis import _PEAK_RADIUS, _true_peak, loudness_blocks


@dataclass(frozen=True)
class Monitor:
    reverse: bool = False
    match: bool = False
    target: float = -20
    skip: bool = False
    threshold: float = -55
    length: float = 0
    route: str = "Auto"
    solo: int = 0
    mute: tuple[int, ...] = ()
    width: float = 1
    lfe: bool = False
    left: int = 1
    right: int = 2


def find_start(reader, start, end, options: Monitor, cancelled):
    limit = 10 ** (options.threshold / 20)
    cursor = end if options.reverse else start
    while not cancelled():
        size = min(65536, cursor - start if options.reverse else end - cursor)
        if size <= 0:
            break
        reader.seek(cursor - size if options.reverse else cursor)
        block = reader.read(size, dtype="float32", always_2d=True)
        if len(block) != size:
            raise EOFError("Incomplete recording")
        hits = np.flatnonzero(np.abs(block).max(axis=1) >= limit)
        if len(hits):
            lead = round(reader.samplerate * 0.005)
            if options.reverse:
                return min(end, cursor - size + int(hits[-1]) + 1 + lead)
            return max(start, cursor + int(hits[0]) - lead)
        cursor += -size if options.reverse else size
    return end if options.reverse else start


def match_gain(reader, start, end, target, loudness, peak, cancelled, channel_mask=0):
    rate = reader.samplerate
    if loudness is not None and peak is not None and start == 0 and end == reader.frames:
        level = loudness
    else:
        reader.seek(start)
        size = min(end - start, rate * 30)
        maximum = 0.0
        if size >= round(rate * 0.4):
            def blocks():
                nonlocal maximum
                remaining = size
                context = None
                while remaining > 0 and not cancelled():
                    count = min(remaining, 65536)
                    block = reader.read(count, dtype="float32", always_2d=True)
                    if len(block) != count:
                        raise EOFError("Incomplete recording")
                    remaining -= count
                    # Delay the last radius until its right-hand samples are available.
                    samples = block if context is None else np.concatenate((context, block))
                    value = _true_peak(
                        samples, cancelled, first_frame=0 if context is None else _PEAK_RADIUS,
                        last_frame=len(samples) - (_PEAK_RADIUS if remaining else 0),
                    )
                    maximum = max(maximum, value)
                    context = samples[-2 * _PEAK_RADIUS :].copy()
                    yield block

            level = loudness_blocks(
                blocks(), rate, reader.channels, channel_mask, frames=size, cancelled=cancelled,
            )
            if level is None or cancelled():
                return 1.0
        else:
            # A short one-shot has no complete LUFS gate. Keep the 10 ms RMS fallback.
            if size <= 0 or cancelled():
                return 1.0
            block = reader.read(size, dtype="float32", always_2d=True)
            if len(block) != size:
                raise EOFError("Incomplete recording")
            window = max(1, rate // 100)
            edges = np.arange(0, size, window)
            sums = np.add.reduceat(np.square(block).mean(axis=1), edges)
            lengths = np.minimum(window, size - edges)
            active = sums > lengths * 1e-6
            if not active.any():
                return 1.0
            level = 10 * np.log10(sums[active].sum() / lengths[active].sum())
            maximum = _true_peak(block, cancelled)
        peak = 20 * np.log10(max(maximum, 1e-12))
    return float(10 ** (min(18, target - level, -1 - peak) / 20))


def monitor_channels(block: np.ndarray, count: int, options: Monitor, mask: int = 0) -> np.ndarray:
    channels = block.shape[1]
    if channels == 2 and options.mute in ((1,), (2,)):
        # Listen to the remaining source at unity in the center, before any matrix decoding.
        keep = 2 - options.mute[0]
        block = block[:, keep:keep + 1]
        channels = 1
    elif options.mute:
        block = block.copy()
        for index in options.mute:
            if 0 < index <= channels:
                block[:, index - 1] = 0
    route = options.route
    if 0 < options.solo <= channels:
        block = block[:, options.solo - 1:options.solo]
    elif route in ("First pair", "Mid", "Side", "Decode M/S"):
        block = block[:, :2]
    elif route == "Custom pair":
        block = block[:, [min(channels, options.left) - 1, min(channels, options.right) - 1]]
    elif route == "Mono":
        block = block.mean(axis=1, keepdims=True)
    elif route == "Ambisonics ACN" and channels >= 4:
        # Horizontal virtual cardioids, ACN/SN3D W, Y, Z, X.
        middle = block[:, 0] * 0.5 + block[:, 3] * 0.354
        side = block[:, 1] * 0.354
        block = np.column_stack((middle + side, middle - side))
    elif channels > 2 and (route == "Stereo mix" or (route == "Auto" and count < channels)):
        layout = [1 << bit for bit in range(32) if mask & (1 << bit)]
        if len(layout) != channels:
            layout = [1, 2, 16, 32] if channels == 4 else [1, 2, 4, 8, 16, 32, 512, 1024]
            if channels == 5:
                layout = [1, 2, 4, 16, 32]
        matrix = np.zeros((channels, 2), dtype=np.float32)
        for i in range(channels):
            speaker = layout[i] if i < len(layout) else 0
            if speaker in (1, 16, 64, 512):
                matrix[i, 0] = 1 if speaker == 1 else 0.707
            elif speaker in (2, 32, 128, 1024):
                matrix[i, 1] = 1 if speaker == 2 else 0.707
            elif speaker == 8:
                matrix[i] = 0.5 if options.lfe else 0
            else:
                matrix[i] = 0.707
        block = block @ (matrix / max(1.0, float(matrix.sum(axis=0).max())))
    if block.shape[1] == 2:
        if route == "Decode M/S":
            mid, side = block[:, 0] * 0.707, block[:, 1] * 0.707
        else:
            mid = (block[:, 0] + block[:, 1]) * 0.5
            side = (block[:, 0] - block[:, 1]) * 0.5
        if route in ("Mid", "Side"):
            block = (mid if route == "Mid" else side)[:, None]
        elif route == "Decode M/S" or options.width != 1:
            block = np.column_stack((mid + side * options.width, mid - side * options.width))
    if block.shape[1] == count:
        return block
    if count == 1:
        return block.mean(axis=1, keepdims=True)
    if block.shape[1] == 1:
        block = np.repeat(block, 2, axis=1)
    if block.shape[1] >= count:
        return block[:, :count]
    pad = np.zeros((len(block), count - block.shape[1]), dtype=np.float32)
    return np.concatenate((block, pad), axis=1)
