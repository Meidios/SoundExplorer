"""Bounded-block event detection. All coordinates refer to source frames."""

import math
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, NamedTuple

import numpy as np
import soundfile as sf  # type: ignore[import-untyped]


def db(linear: float) -> float:
    return round(20 * math.log10(max(1e-10, linear)), 3)


def _envelope(reader: Any, start: int, end: int, hop: int, check: Callable[[], None]) -> tuple[np.ndarray, np.ndarray]:
    n = math.ceil((end - start) / hop)
    if n > 4_000_000:
        raise ValueError("Analyze a smaller frame range (up to 4 million analysis bins).")
    env = np.zeros(n, dtype=np.float32)
    energy = np.zeros(n, dtype=np.float64)
    reader.seek(start)
    count = max(1, 1_000_000 // (hop * reader.channels))
    for i in range(0, n, count):
        check()
        size = min(count * hop, end - start - i * hop)
        block = reader.read(size, dtype="float32", always_2d=True)
        if len(block) != size or not np.isfinite(block).all():
            raise ValueError("Invalid or truncated audio.")
        peak = np.abs(block).max(axis=1)
        bins = np.arange(0, size, hop)
        part = np.maximum.reduceat(peak, bins)
        energy[i : i + len(part)] = np.add.reduceat(np.square(block).mean(axis=1), bins, dtype=np.float64)
        env[i : i + len(part)] = part
    return env, energy


def _segments(
    env: np.ndarray, p: Any, rate: int, hop: int, check: Callable[[], None]
) -> Iterator[tuple[int, int, float]]:
    gate = 10 ** (p.threshold_db / 20)
    gap = max(1, round(rate * p.min_gap_ms / 1000 / hop))
    if p.mode in ("continuous", "loop_candidate"):
        width = max(1, round(p.window_sec * rate / hop))
        for i in range(0, len(env) - width + 1, max(1, width // 2)):
            check()
            part = env[i : i + width]
            level = float(part.mean())
            if level < gate:
                continue
            variation = float(part.std()) / level
            if p.mode == "loop_candidate":
                edge = max(1, width // 10)
                variation += float(np.abs(part[:edge] - part[-edge:]).mean()) / level
            yield i, i + width, round(1 / (1 + variation), 5)
        return
    start = -1
    last = -1
    for pos in np.flatnonzero(env >= gate):
        i = int(pos)
        if start < 0:
            start = i
        elif i - last > gap:
            yield start, last + 1, 0
            start = i
        elif p.mode == "transient" and i - start >= gap and i >= 5:
            # Split a fresh attack over a decaying tail, ignoring isolated zero crossings.
            if env[i] > 3 * max(gate, float(env[i - 5 : i].max())):
                yield start, i, 0
                start = i
        last = i
        if i % 2048 == 0:
            check()
    if start >= 0:
        yield start, last + 1, 0


REGION_PRESETS = (
    ("Short one-shot", (-55, 30, 10, "transient")),
    ("Foley", (-52, 75, 40, "transient")),
    ("Impact", (-58, 100, 25, "transient")),
    ("Series", (-60, 140, 60, "silence")),
    ("Ambience", (-75, 500, 1000, "silence")),
)


@dataclass(frozen=True)
class RegionSettings:
    threshold_db: float = -80
    min_gap_ms: float = 100
    min_dur_ms: float = 50
    mode: str = "silence"

    @classmethod
    def from_config(cls, config: dict) -> "RegionSettings":
        if config.get("region_auto", True):
            return DEFAULT_REGIONS
        return cls(config.get("region_threshold_db", -80), config.get("region_min_gap_ms", 100),
                   config.get("region_min_dur_ms", 50), config.get("region_mode", "silence"))


DEFAULT_REGIONS = RegionSettings(mode="auto")
AUTO_REGION_VERSION = 7


def _moving_power(power: np.ndarray, width: int) -> np.ndarray:
    left = width // 2
    padded = np.pad(power, (left, width - left - 1), mode="edge")
    return np.convolve(padded, np.full(width, 1 / width, dtype=np.float32), mode="valid")


def _background(power: np.ndarray, env: np.ndarray) -> np.ndarray:
    # Digital handles are not room tone. Smooth inside the recorded material
    # so adding silence at either end cannot move the percentile or block grid.
    recorded = env > 0
    if not recorded.any():
        return np.full_like(power, 1e-13)
    start, end = int(recorded.argmax()), len(env) - int(recorded[::-1].argmax())
    if end - start <= 20:
        # A single click does not contain a usable noise reference.
        return np.full_like(power, max(1e-13, float(power.max()) * 1e-9))
    smooth = _moving_power(power[start:end], 11)
    floor = _noise_floor(smooth, env[start:end])
    # An isolated, level noise burst (e.g. a short air puff) may have no
    # internal contrast. Clean handles supply the missing reference. Avoid
    # promoting very low recorder noise just because the file was padded.
    if (start >= 20 and end <= len(power) - 20 and end - start <= 500
            and smooth.min() > 1e-8 and smooth.max() < 8 * floor.min()):
        floor = floor / 16
    return np.pad(floor, (start, len(power) - end), mode="edge")


def _noise_floor(smooth: np.ndarray, env: np.ndarray) -> np.ndarray:
    width = 100
    count = len(smooth) // width
    peak = float(smooth.max())
    # The input silence check is separate. Keep this numerical guard below
    # the measured noise of quiet recordings so gain cannot clip their tails.
    minimum = max(1e-18, peak * 1e-9)
    if count >= 2:
        blocks = smooth[:count * width].reshape(count, width)
        peaks = env[:count * width].reshape(count, width)
        low, mid, high = np.percentile(blocks, (20, 50, 80), axis=1)
        # Slow decays can look stationary for 100 ms. A continuing drop
        # over the next 400 ms disqualifies them as noise references.
        future = np.lib.stride_tricks.sliding_window_view(np.pad(mid, (0, 4), mode="edge"), 5)
        steady = (high < 1.3 * low) & (mid < peak / 8) & (mid <= 2 * future.min(axis=1))
        # A two-millisecond crest measurement still spans 16 samples at 8 kHz.
        crests = np.maximum(peaks[:, ::2], peaks[:, 1::2])
        noise = steady & (np.median(crests ** 2, axis=1) > 3.5 * mid)
        indices = np.flatnonzero(noise)
        if len(indices) >= 2 and indices[-1] - indices[0] >= count / 3:
            edges = np.column_stack((indices * width, (indices + 1) * width - 1))
            levels = np.maximum(mid[indices], minimum)
            return np.interp(np.arange(len(smooth)), edges.ravel(), np.repeat(levels, 2)).astype(np.float32)
    low, median, high = np.percentile(smooth, (5, 50, 95))
    floor = max(minimum, float(median if high < 8 * low else low))
    if low > minimum and np.median(env ** 2) < 2.5 * median and median < 2 * low:
        # Protect sustained notes, except when a stable tonal bed is present
        # both before and after a much louder attack.
        loud = np.flatnonzero(smooth >= median * 32)
        if not len(loud) or loud[0] < 50 or loud[-1] >= len(smooth) - 50:
            floor = max(minimum, float(low) / 16)
        else:
            # The trough of a low-frequency cycle underestimates its bed.
            floor = float(median)
    return np.full_like(smooth, floor)


def _treble_detail(spectrum: np.ndarray) -> np.ndarray:
    """Mid/Side powers in two adjacent 2 kHz bands and Mid power left after fitting one spike."""
    from scipy.fft import fft  # type: ignore[import-untyped]

    mid = spectrum[:, 0] + spectrum[:, 1]
    side = spectrum[:, 0] - spectrum[:, 1]
    bins = mid.real ** 2 + mid.imag ** 2
    power = bins.reshape(len(mid), 2, -1).sum(axis=2)
    diffuse = (side.real ** 2 + side.imag ** 2).reshape(len(mid), 2, -1).sum(axis=2)
    # Only test focused frames. A single ringing tone concentrates most
    # of its energy in one Hann lobe, even at the boundary of the bands.
    total = power.sum(axis=1)
    focused = (power > 4 * diffuse).all(axis=1) & (3 * bins.max(axis=1) < total)
    residual = np.zeros(len(mid), dtype=np.float32)
    if focused.any():
        # A single sample produces a constant magnitude and a linear phase
        # ramp. Search a 4x oversampled grid of delays for its best fit.
        peak = np.abs(fft(mid[focused], n=4 * mid.shape[1], axis=1)).max(axis=1)
        residual[focused] = total[focused] - peak ** 2 / mid.shape[1]
    return np.vstack((power.T, diffuse.T, residual))


def _band_power(block: np.ndarray, hop: int, rate: int) -> tuple[np.ndarray, np.ndarray | None, np.ndarray | None]:
    """Four ms Hann windows, stepped by two ms. Sum power before combining channels."""
    from scipy.fft import rfft

    width = 4 * hop
    frames = np.lib.stride_tricks.sliding_window_view(block, width, axis=0)[::2 * hop]
    window = np.hanning(width).astype(np.float32)
    freqs = np.fft.rfftfreq(width, 1 / rate)
    bands = [(0, 500), (500, 2000), (2000, 8000), (8000, 16000)]
    # Keep the broad bands intact. Only compare complete adjacent treble bands.
    if rate >= 32000:
        bands.extend([(8000, 12000), (12000, 16000)])
    if rate >= 40000:
        bands.append((16000, 20000))
    edges = freqs.searchsorted(bands)
    result = np.empty((len(bands), len(frames)), dtype=np.float32)
    # Split the low mids into octaves so a reflection in one octave
    # cannot mask a change of stereo width in the other.
    stereo = detail = None
    if block.shape[1] == 2:
        stereo_edges = freqs.searchsorted([(500, 1000), (1000, 2000), bands[2], *bands[4:]])
        stereo = np.empty((len(stereo_edges), 2, len(frames)), dtype=np.float32)
        if rate >= 44000:
            # Sixteen bins span approximately 18–22 kHz at a 4 ms window.
            first = round(18000 * width / rate)
            detail = np.empty((5, len(frames)), dtype=np.float32)
    batch = max(1, 262144 // (width * block.shape[1]))
    scale = 2 / (width * np.sum(window ** 2) * block.shape[1])
    for start in range(0, len(frames), batch):
        tapered = np.multiply(frames[start:start + batch], window, order="C")
        spectrum = rfft(tapered, axis=-1)
        power = (spectrum.real ** 2 + spectrum.imag ** 2).sum(axis=1)
        power[:, 0] *= .5
        output = slice(start, start + batch)
        for band, (lo, hi) in enumerate(edges):
            result[band, output] = power[:, lo:hi].sum(axis=1) * scale
        if stereo is not None:
            end = stereo_edges[-1, 1]
            difference = spectrum[:, 0, :end] - spectrum[:, 1, :end]
            side = (difference.real ** 2 + difference.imag ** 2) * .5
            # Mean channel power equals Mid power plus Side power.
            for band, (lo, hi) in enumerate(stereo_edges):
                stereo[band, 1, output] = side[:, lo:hi].sum(axis=1) * scale
                total = power[:, lo:hi].sum(axis=1) * scale
                stereo[band, 0, output] = np.maximum(total - stereo[band, 1, output], 0)
            if detail is not None:
                detail[:, output] = _treble_detail(spectrum[:, :, first:first + 16]) * (.5 * scale)
    return result, stereo, detail


def _contrast(power: np.ndarray, fast: int, slow: int) -> tuple[np.ndarray, np.ndarray]:
    short = _moving_power(power, fast)
    before = np.maximum(np.roll(short, fast // 2), np.roll(_moving_power(power, slow), slow // 2))
    return before, np.roll(short, -fast // 2)


def _burst_levels(power: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    # Compare a 12 ms burst with 24 ms on either side. Allow 8 ms for
    # the attack to decay before measuring the following background.
    background = _moving_power(power, 12)
    reference = np.maximum(np.roll(background, 6), np.roll(background, -16))
    return reference, np.roll(_moving_power(power, 6), -3)


def _bright_bursts(bands: np.ndarray, total: np.ndarray, noise: np.ndarray) -> np.ndarray:
    """Look for short high-frequency attacks masked by a louder decay."""
    bursts = np.zeros(len(total), dtype=bool)
    if len(bands) < 6 or len(total) < 34:
        return bursts

    # A broadband reflection lifts the midrange too. Require the treble
    # contrast to exceed both the local background and that common rise.
    reference, level = _burst_levels(bands[2])
    mid_rise = level / np.maximum(reference, noise * .1)
    required = np.maximum(16, 8 * mid_rise)
    minimum = np.maximum(total * 2.5e-7, 1e-14)
    previous_support = np.zeros_like(bursts)
    previous_attack = np.zeros_like(bursts)
    for band in bands[4:]:
        reference, level = _burst_levels(band)
        reference = np.maximum(reference, minimum)
        contrast = level / reference
        # One band must persist in two disjoint windows. Its neighbour
        # must also rise, even if its attack is partly masked.
        early = np.maximum(band, np.roll(band, -1))
        late = np.maximum(np.roll(band, -4), np.roll(band, -5))
        sustained = np.minimum(early, late) > np.maximum(3 * reference, .05 * level)
        attack = sustained & (contrast >= required)
        support = contrast >= 8
        bursts |= (attack & previous_support) | (support & previous_attack)
        previous_support, previous_attack = support, attack
    bursts[:12] = False
    bursts[-21:] = False  # Require both background windows inside the file.
    return bursts


def _spectral_attacks(bands: np.ndarray, floor: np.ndarray, rise: np.ndarray) -> np.ndarray:
    # The first spectrum is centered at 2 ms. Compare 8 ms on each side
    # with a 32 ms history, accepting a new timbre over a louder decay.
    count = bands.shape[1]
    if not count:
        return np.zeros(len(floor), dtype=bool)
    votes = np.zeros(count, dtype=np.uint8)
    strongest = np.zeros(count, dtype=np.float32)
    novel = np.zeros(count, dtype=np.float32)
    total = np.zeros(count, dtype=np.float32)
    noise = floor[:count * 2:2]
    for band in bands[:4]:
        before, after = _contrast(band, 4, 16)
        # A single bad sample affects at most two consecutive spectra.
        # Confirm the new energy across non-overlapping windows.
        early = np.maximum(band, np.roll(band, -1))
        late = np.maximum(np.roll(band, -3), np.roll(band, -4))
        sustained = np.minimum(early, late)
        contrast = np.minimum(after, sustained * 4) / np.maximum(before, noise * .1)
        votes += contrast >= 6
        np.maximum(strongest, contrast, out=strongest)
        total += after
        np.maximum(novel, np.where(contrast > 100, after, 0), out=novel)
    evidence = np.zeros(len(floor), dtype=bool)
    # Each comparison falls halfway between two consecutive window centers.
    broad = ((votes >= 2) & (strongest >= 14)) | (strongest >= 64)
    # A quiet bright click can arrive over a bass tail with almost no
    # broadband increase. Require a meaningful share of the new spectrum.
    distinctive = (novel > .02 * total) & (novel > 8 * noise)
    bursts = _bright_bursts(bands, total, noise)
    local_rise = rise[:count * 2]
    evidence[:count * 2] = ((np.repeat(broad, 2) & (local_rise >= 3))
                            | (np.repeat(distinctive, 2) & (local_rise >= .9))
                            | (np.repeat(bursts, 2) & (local_rise >= .5)))
    evidence[-12:] = False  # The last confirmation window would wrap around.
    return evidence


def _coherent_bursts(stereo: np.ndarray, after: np.ndarray, rise: np.ndarray, wide: np.ndarray) -> np.ndarray:
    """Detect a focused attack emerging from a wider, spectrally similar tail."""
    count = stereo.shape[-1]
    evidence = np.zeros(len(after), dtype=bool)
    level = after[:2 * count:2]
    minimum = np.maximum(1e-14, level * 1e-7)
    for band, (mid, side) in enumerate(stereo):
        # Compare the 12 ms attack with its surroundings, leaving 8 ms
        # after the burst for decay. Use longer references for the treble.
        treble = band >= 3
        width = 12 if treble else 6
        left, right = width // 2, -10 - width // 2
        mid_average = _moving_power(mid, 6)
        background = _moving_power(mid, width) if treble else mid_average
        reference = np.maximum(np.roll(background, left), np.roll(background, right))
        reference = np.maximum(reference, minimum)
        energy = np.roll(mid_average, -3)
        # Confirm energy in disjoint windows to reject a single sample.
        early = np.maximum(mid, np.roll(mid, -1))
        late = np.maximum(np.roll(early, -3), np.roll(mid, -5))
        sustained = np.minimum(early, late) > np.maximum(2 * reference, .05 * energy)
        candidate = wide & (energy > 8 * reference) & sustained
        if not candidate.any():
            continue

        # Compare the Mid/Side ratio to both flanks of the attack.
        # A silent handle provides no spatial reference.
        side_average = _moving_power(side, 6)
        diffuse = _moving_power(side, width) if treble else side_average
        ratio = background / np.maximum(diffuse, 1e-14)
        surrounding = np.maximum(np.roll(ratio, left), np.roll(ratio, right))
        required = np.maximum(20, 8 * surrounding) if treble else np.maximum(48, 6 * surrounding)
        candidate &= np.minimum(np.roll(diffuse, left), np.roll(diffuse, right)) > 1e-14
        candidate &= energy > required * np.maximum(np.roll(side_average, -3), 1e-14)
        if not treble:
            candidate &= energy > .02 * level
        candidate[:12] = False
        candidate[-21:] = False
        # Allow the full-band gate to open one spectral step later.
        candidate[1:] |= candidate[:-1]
        evidence[:2 * count] |= np.repeat(candidate, 2) & (rise[:2 * count] >= (.5 if treble else 1.5))
    return evidence


def _treble_peaks(detail: np.ndarray, stereo: np.ndarray, level: np.ndarray, floor: np.ndarray) -> np.ndarray:
    """Recover short attacks diluted by the 12 ms average in a continuous tail."""
    mid, side, residual = detail[:2], detail[2:4], detail[4]
    energy = mid.sum(axis=0)
    # Require support in the lower treble as well as energy that cannot
    # be explained by one sample. Ignore the numerical floor of filtered audio.
    lower_mid, lower_side = stereo[4]  # 12–16 kHz
    peaks = (energy > np.maximum(level * 1e-6, 1e-13)) & (residual > .4 * energy)
    peaks &= lower_mid > np.maximum(2 * lower_side, .25 * energy)
    peaks[:14] = False
    peaks[-14:] = False
    if not peaks.any():
        return peaks

    # Compare each half with 24 ms on either side, skipping the two
    # nearest frames to keep the attack out of its own noise estimate.
    references = np.zeros_like(energy)
    for band, diffuse in zip(mid, side, strict=True):
        background = _moving_power(band, 12)
        width = _moving_power(diffuse, 12)
        reference = np.maximum(np.roll(background, 8), np.roll(background, -9))
        references += reference
        ratio = background / np.maximum(width, 1e-14)
        focus = np.maximum(np.roll(ratio, 8), np.roll(ratio, -9))
        peaks &= np.minimum(np.roll(width, 8), np.roll(width, -9)) > 1e-14
        peaks &= band > 3 * reference
        peaks &= band > 3 * focus * diffuse

    if not peaks.any():
        return peaks
    # Near the opening gate, require a separate, focused 500 Hz–2 kHz
    # attack 4–10 ms before the treble peak. The windows cannot overlap.
    body, spread = stereo[:2].sum(axis=0)
    centered = (body > 32 * spread) & (body > .1 * level)
    precursor = np.roll(centered, 2) | np.roll(centered, 3) | np.roll(centered, 4) | np.roll(centered, 5)
    strong = (energy > 8 * side.sum(axis=0)) & (level > 12 * floor)
    return peaks & ((strong & (residual > 3 * references)) | (precursor & (residual > 2 * references)))


def _supplement(candidates: np.ndarray, extra: np.ndarray, separation: int) -> np.ndarray:
    """Keep lower-priority candidates away from stronger existing cuts."""
    if not len(extra):
        return candidates
    isolated = candidates.searchsorted(extra - separation + 1) == candidates.searchsorted(extra + separation)
    return np.sort(np.concatenate((candidates, extra[isolated])))


def _attacks(power: np.ndarray, floor: np.ndarray, bands: np.ndarray, stereo: np.ndarray | None,
             detail: np.ndarray | None, trigger: np.ndarray) -> np.ndarray:
    before, after = _contrast(power, 8, 32)
    before = np.maximum(before, floor)
    rise = after / before
    rise[:32] = 0
    rise[-8:] = 0
    sustained = np.minimum(power, np.roll(power, -1)) > before * 2
    full = (rise >= 16) & sustained
    # A new impact over a still-loud tail may only lift broadband power
    # by 6–12 dB. Require a sharp edge, support after it and evidence of
    # the previous decay. A continuous swell or a single spike fails these.
    short = _moving_power(power, 4)
    edge = np.roll(short, -2) / np.maximum(np.roll(short, 2), floor)
    tail = _moving_power(power, 24)
    decaying = np.roll(tail, 44) >= 1.10 * np.roll(tail, 12)
    renewed = ((rise >= 3.2) & (edge >= 3.1) & decaying
               & (np.roll(after, -8) >= before * 2.2) & sustained)
    renewed[:56] = False
    renewed[-16:] = False
    full |= renewed
    spectral = _spectral_attacks(bands, floor, rise)
    candidates = np.flatnonzero((full | spectral) & (after >= 32 * floor))
    if stereo is not None and stereo.shape[-1] >= 34:
        # Dither on dual mono can produce a large change in Mid/Side ratio.
        # Require a stereo bed over the surrounding 100 ms.
        total_mid, total_side = stereo.sum(axis=0)
        wide = _moving_power(total_side - .1 * total_mid, 50) > 0
        if wide.any():
            focused = _coherent_bursts(stereo, after, rise, wide)
            extra = np.flatnonzero(focused & trigger & (after >= 12 * floor))
            candidates = _supplement(candidates, extra, 50)
            if detail is not None:
                end = 2 * len(wide)
                peaks = _treble_peaks(detail, stereo, after[:end:2], floor[:end:2])
                gated = trigger[:end] & (after[:end] >= 6 * floor[:end])
                extra = np.flatnonzero(np.repeat(peaks & wide, 2) & gated)
                candidates = _supplement(candidates, extra, 100)
    if not len(candidates):
        return candidates
    # Spectral windows can anticipate an isolated spike by several bins.
    # Reject candidates whose 8 ms energy comes almost entirely from one bin.
    if len(power) >= 8:
        local = np.lib.stride_tricks.sliding_window_view(power, 8)
        windows = local[np.minimum(candidates, len(local) - 1)]
        candidates = candidates[windows.max(axis=1) < .97 * windows.sum(axis=1)]
        if not len(candidates):
            return candidates
    groups = np.flatnonzero(np.diff(candidates) > 12) + 1
    return np.array([group[rise[group].argmax()] for group in np.split(candidates, groups)])


def _active_ranges(activity: np.ndarray, smooth: np.ndarray, attacks: np.ndarray) -> Iterator[tuple[int, int]]:
    active = (smooth > 2.5) & (activity > 2)
    pairs = np.flatnonzero(active[:-1] & active[1:])
    if not len(pairs):
        return
    a = int(pairs[0])
    # Bridge brief fluctuations in a scrape or a noisy decay.
    for cut in np.flatnonzero(np.diff(pairs) >= 26):
        b = int(pairs[cut]) + 2
        following = int(pairs[cut + 1])
        if following - b < 80 and smooth[following:following + 20].max() < 40:
            continue
        # Distant reflections can dip just below release and return briefly.
        # Bridge only a weak continuation of a long decay, never clean silence
        # or a fresh attack at the far side of the gap.
        if (following - b < 250 and b - a >= 250 and smooth[following:following + 250].max() < 32
                and smooth[max(a, b - 3000):b].max() > 10000 and np.median(activity[b:following]) > 1
                and attacks.searchsorted(following - 8) == attacks.searchsorted(following + 20)):
            continue
        yield a, b
        a = following
    yield a, int(pairs[-1]) + 2


def _candidate_segments(power: np.ndarray, activity: np.ndarray, smooth: np.ndarray,
                        trigger: np.ndarray, attacks: np.ndarray,
                        check: Callable[[], None]) -> Iterator[tuple[int, int]]:
    for i, (a, b) in enumerate(_active_ranges(activity, smooth, attacks)):
        if i % 256 == 0:
            check()
        range_start = a
        triggers = trigger[a:b - 1]
        if not triggers.any():
            continue
        first = a + int(triggers.argmax())
        for attack in attacks[attacks.searchsorted(first + 50):attacks.searchsorted(b - 2)]:
            pos = int(attack)
            if pos - a < 50 or not trigger[pos]:
                continue
            previous = power[max(a, pos - 200):pos].max()
            incoming = power[pos:min(b, pos + 20)].max()
            if incoming < previous * .004:
                continue
            # A quieter second hit must not hide the original peak when
            # rejecting distant reflections in the same continuous decay.
            if smooth[pos:pos + 30].max() < 128 and incoming < .0001 * power[max(range_start, pos - 3000):pos].max():
                continue
            if pos - a < 100 and (incoming > previous * 64 or power[pos - 12:pos].mean() > previous * .01):
                continue
            yield a, pos
            a = pos
        # Follow the remaining decay below the opening gate. Require actual
        # signal in each bin so the smoothed envelope cannot add silence.
        if b - a >= 40:
            limit = min(len(activity), b + 24)
            while b < limit and smooth[b] > 1.8 and activity[b] > 1.5:
                b += 1
        yield a, b


def _connected_cuts(power: np.ndarray, body: np.ndarray, attacks: np.ndarray, count: int) -> list[int] | None:
    """A continuous bed can cross the noise gate on every beat or rustle."""
    if len(body) < 1200 or count < 4:
        return None
    peak = body.max()
    # Test for a persistent bed before interpreting the apparent gate gaps.
    # Even a regular train of short clicks has real quiet between pulses.
    if not body.all() or np.count_nonzero(body < peak / 2000) > len(body) / 20:
        return None
    blocks = np.maximum.reduceat(body, np.arange(0, len(body), 250))
    dense = np.percentile(blocks, 10) >= peak / 50
    if not dense and len(body) < 10000:
        return None
    # Only a distinctly accented series warrants cuts in continuous material.
    # Compare against the preceding beat as well as the immediate attack edge.
    before, after = _contrast(power, 8, 120)
    hot = (after > peak / 4) & (after > 8 * before)
    hot[:120] = hot[-8:] = False
    candidates = np.flatnonzero(hot)
    accents = []
    for group in np.split(candidates, np.flatnonzero(np.diff(candidates) > 40) + 1):
        if len(group):
            pos = int(group[(after[group] / np.maximum(before[group], 1e-13)).argmax()])
            if power[pos:pos + 8].max() < 7.5 * after[pos]:
                accents.append(pos)
    # Scattered, mostly unaccented movement has no dependable subdivisions.
    if len(body) >= 3000 and len(accents) * 2 < max(count, len(attacks)):
        return []
    if not dense or len(accents) < 3:
        return None
    cuts: list[int] = []
    for pos in accents:
        if pos - (cuts[-1] if cuts else 0) < 200:
            continue
        lead = attacks[attacks.searchsorted(pos - 120):attacks.searchsorted(pos)]
        cuts.append(int(lead[0]) if len(lead) else pos)
    return cuts


def _independent_attacks(power: np.ndarray, parts: list[tuple[int, int]]) -> bool:
    """Retain sharp, separately decaying hits, including a faint hit on a tail."""
    for i, (a, b) in enumerate(parts[:-1]):
        if b != parts[i + 1][0] or b - a < 32:
            return False
        if b - a < 130 and power[b - 16:b].mean() * 1000 > power[a:b].max():
            return False
        head = power[a:a + 32].mean()
        if head < 2 * power[b - 32:b].mean() or head < 1.4 * power[a:b].mean():
            return False
    return True


def _body_cuts(body: np.ndarray, attacks: np.ndarray) -> Iterator[int]:
    """Find groups of prominent sound, then recover the leading edge of each."""
    # 32 ms power de-emphasizes individual clicks in a complex gesture. A
    # relative level keeps a low recording level from hiding an entire series.
    hot = np.flatnonzero(body >= body.max() / 80)
    groups = np.split(hot, np.flatnonzero(np.diff(hot) > 300) + 1)
    cores: list[tuple[int, int, float]] = []
    for group in groups:
        start, stop = int(group[0]), int(group[-1]) + 1
        level = float(body[start:stop].max())
        if cores:
            prev, end, previous = cores[-1]
            # A short dip next to a weak secondary peak is part of the motion.
            if start - end < 550 and min(previous, level) < body[end:start].mean() * 12:
                cores[-1] = prev, stop, max(previous, level)
                continue
        cores.append((start, stop, level))
    for (_, a, previous), (b, end, strength) in zip(cores, cores[1:]):
        quiet = body[a:b].mean()
        if b - a >= 550 and min(previous, strength) < quiet * 32:
            # With diffuse movement on both sides, cut in the middle of the
            # lull rather than waiting for the next loud transient.
            margin = (b - a) // 4
            yield a + margin + int(body[a + margin:b - margin].argmin())
            continue
        # A centred window looks ahead. Prefer a measured leading transient,
        # retaining soft material immediately before it.
        main = b + int((body[b:end] >= strength / 10).argmax())
        start = max(a + 1, main - 150)
        near = attacks[attacks.searchsorted(main - 80):attacks.searchsorted(main + 18)]
        low = np.flatnonzero(body[start:main] < max(quiet * 2, strength / 1000))
        edge = start + int(low[-1]) if len(low) else start
        yield min(edge, int(near[0])) if len(near) else edge


def _group_segments(power: np.ndarray, attacks: np.ndarray, parts: list[tuple[int, int]],
                    check: Callable[[], None]) -> Iterator[tuple[int, int]]:
    if len(parts) <= 1 or _independent_attacks(power, parts):
        yield from parts
        return
    body = _moving_power(power, 32)
    a, b = parts[0][0], parts[-1][1]
    check()
    local_attacks = attacks[attacks.searchsorted(a):attacks.searchsorted(b)] - a
    cuts = _connected_cuts(power[a:b], body[a:b], local_attacks, len(parts))
    if cuts is not None:
        # The noise estimate includes the sustained sound itself. Recover the
        # whole recorded bed, without extending through digital handles.
        recorded = power > 0
        start = int(recorded.argmax())
        for cut in cuts:
            yield start, a + cut
            start = a + cut
        yield start, len(power) - int(recorded[::-1].argmax())
        return
    # Edited variation reels often have seconds between performances and
    # several short pauses inside each. Keep those internal pauses playable.
    gaps = np.array([c - b for (_, b), (c, _) in zip(parts, parts[1:])])
    pauses = gaps[gaps > 0]
    reel = len(parts) > 2 * len(pauses) and len(pauses) >= 3 and np.median(pauses) >= 1500
    breaks = []
    for i in np.flatnonzero(gaps > 0):
        a, b = parts[i]
        c, d = parts[i + 1]
        if reel:
            split = c - b >= 600
        else:
            # A return to genuine quiet is sufficient even for short clicks.
            local = max(body[a:b].max(), body[c:d].max())
            quiet = power[b:c].mean() < local / (100 if c - b >= 600 else 500)
            split = quiet or len(parts) == len(pauses) + 1
        if split:
            breaks.append(int(i) + 1)
    first = 0
    for last in [*breaks, len(parts)]:
        check()
        group = parts[first:last]
        first = last
        a, b = group[0][0], group[-1][1]
        if reel:
            yield a, b
            continue
        if len(group) == 1 or _independent_attacks(power, group):
            yield from group
            continue
        local_attacks = attacks[attacks.searchsorted(a):attacks.searchsorted(b)] - a
        cuts = list(_body_cuts(body[a:b], local_attacks))
        start = a
        if cuts:
            # An underestimated noise floor can open long before the first
            # step. Retain its approach without including an idle noise bed.
            head = body[a:a + cuts[0]]
            lead = int((head >= head.max() / 200).argmax())
            if lead > 130:
                start += lead - 60
        for cut in cuts:
            yield start, a + cut
            start = a + cut
        yield start, b


def _automatic_segments(power: np.ndarray, floor: np.ndarray, activity: np.ndarray,
                        bands: np.ndarray, stereo: np.ndarray | None, detail: np.ndarray | None,
                        check: Callable[[], None]) -> Iterator[tuple[int, int]]:
    """Measure attacks every millisecond, with independent opening and release tests."""
    check()
    # Outside the file, use silence for the release window. Repeating the
    # last sample can extend a tail on the strength of a single noisy bin.
    smooth = np.convolve(np.pad(activity, 5), np.full(11, 1 / 11, dtype=np.float32), mode="valid")
    strong = activity > 8
    trigger = np.zeros(len(power), dtype=bool)
    trigger[:-2] = strong[:-2] & strong[1:-1] & strong[2:] & (smooth[1:-1] > 8)
    # A short click can straddle only two bins. Reject single-sample spikes.
    short = activity > 32
    trigger[:-1] |= short[:-1] & short[1:]
    if not trigger.any():
        return
    attacks = _attacks(power, floor, bands, stereo, detail, trigger)
    parts = list(_candidate_segments(power, activity, smooth, trigger, attacks, check))
    yield from _group_segments(power, attacks, parts, check)


class Take(NamedTuple):
    start: int
    end: int
    onset: int
    peak: int
    rms_peak: int


@dataclass(frozen=True)
class TakeSettings:
    pre_ms: int = 0
    post_ms: int = 0
    sync: str = "onset"
    manual_ms: int = 0

    @classmethod
    def from_config(cls, config: dict) -> "TakeSettings":
        return cls(config.get("take_pre_ms", 0), config.get("take_post_ms", 0),
                   config.get("take_sync", "onset"), config.get("take_manual_ms", 0))

    def bounds(self, event: Take, rate: int, lower: int, upper: int) -> tuple[int, int, int]:
        start = max(lower, event.start - round(rate * self.pre_ms / 1000))
        end = min(upper, event.end + round(rate * self.post_ms / 1000))
        sync = {"start": event.start, "onset": event.onset, "peak": event.peak, "rms_peak": event.rms_peak,
                "manual": event.start + round(rate * self.manual_ms / 1000)}[self.sync]
        return start, end, min(end - 1, max(start, sync))


def _onset_bin(energy: np.ndarray, start: int, end: int) -> int:
    """Keep a quiet lead-in playable while syncing a sharp main attack."""
    head = energy[start:min(end, start + 100)]
    if len(head) < 3 or head[0] >= head.max() * .01:
        return start
    # A gradual swell should retain its natural start. Look for a sustained
    # step, not just the loudest sample in the first 100 ms.
    previous = np.maximum.accumulate(head[:-2])
    level = np.minimum(head[1:-1], head[2:])
    steps = np.flatnonzero((level >= head.max() * .01) & (level > previous * 8))
    return start + 1 + int(steps[0]) if len(steps) else start


def _rms_peak(energy: np.ndarray, hop: int, frames: int, window: int = 10) -> int:
    # Center of the loudest 20 ms window, using all channels before downmix.
    # Short events have just one window. The last bin may be incomplete.
    width = min(window, len(energy))
    if width == len(energy):
        return frames // 2
    sums = np.convolve(energy, np.ones(width), mode="valid")
    sums[-1] *= width * hop / (frames - (len(energy) - width) * hop)
    start = int(sums.argmax()) * hop
    return (start + min(start + width * hop, frames)) // 2


def transient_anchor(path: str, event: Take, rate: int, check: Callable[[], None]) -> int:
    """Align sharp events at onset and slow swells at the center of their strongest energy."""
    if event.rms_peak - event.onset <= .035 * rate:
        return event.onset
    # Compare the first 16 ms against the body, independently of level or polarity.
    # Only read two small windows, even for a long ambience or cached recording.
    hop = max(1, round(.002 * rate))
    lo = max(event.start, event.rms_peak - 80 * hop)
    hi = min(event.end, event.rms_peak + 80 * hop)
    with sf.SoundFile(path) as reader:
        _, attack = _envelope(reader, event.onset, min(event.end, event.onset + 8 * hop), hop, check)
        _, body = _envelope(reader, lo, hi, hop, check)
    # Suppress isolated spikes before locating a broad crest. Average the
    # surrounding high-energy windows so noise on a swell doesn't jitter the sync.
    body = np.minimum(body, np.maximum(np.r_[body[1:], 0.], np.r_[0., body[:-1]]))
    width = min(20, len(body))
    power = np.convolve(body, np.full(width, 1 / width), mode="valid")
    peak = power.max()
    if peak <= 0 or np.median(attack) >= peak * .18:
        return event.onset
    weights = np.maximum(power - .7 * peak, 0)
    center = np.average(np.arange(len(power)), weights=weights) + width / 2
    return min(event.end - 1, lo + round(center * hop))


class DetectedRegions(list[tuple[float, float]]):
    """Keep the ratio-based waveform interface and carry exact sync data to the GUI."""

    def __init__(self, takes: list[Take], frames: int):
        super().__init__((t.start / frames, t.end / frames) for t in takes)
        self.takes = takes


def _join_spectra(chunks: list[np.ndarray]) -> np.ndarray | None:
    if not chunks:
        return None
    return chunks[0] if len(chunks) == 1 else np.concatenate(chunks, axis=-1)


class RegionDetector:
    """Keep per-bin summaries and just enough input for the next streaming window."""
    def __init__(self, settings: RegionSettings):
        self.settings = settings
        self.frames = 0
        self.rate = 0
        self.hop = 1
        self.chunks: list[np.ndarray] = []
        self.band_chunks: list[np.ndarray] = []
        self.stereo_chunks: list[np.ndarray] = []
        self.detail_chunks: list[np.ndarray] = []
        self.tail = np.empty((0, 1), dtype=np.float32)
        self.band_tail = self.tail

    def feed(self, block: np.ndarray, rate: int) -> None:
        self.rate = rate
        auto = self.settings.mode == "auto"
        self.hop = max(1, round(rate * (0.001 if auto else 0.002)))
        self.frames += len(block)
        if not len(block):
            return
        if block.dtype.kind != "f":
            block = block.astype(np.float32)
        if block.ndim == 1:
            block = block[:, None]
        if auto:
            samples = np.concatenate((self.band_tail, block)) if len(self.band_tail) else block
            if len(samples) >= 4 * self.hop:
                bands, stereo, detail = _band_power(samples, self.hop, rate)
                self.band_chunks.append(bands)
                if stereo is not None:
                    self.stereo_chunks.append(stereo)
                if detail is not None:
                    self.detail_chunks.append(detail)
                samples = samples[bands.shape[1] * 2 * self.hop:]
            self.band_tail = samples.copy()
        if len(self.tail):
            block = np.concatenate((self.tail, block))
        end = len(block) // self.hop * self.hop
        if end:
            self.chunks.append(self._summarize(block[:end], self.hop))
        self.tail = block[end:].copy()

    def _summarize(self, block: np.ndarray, width: int) -> np.ndarray:
        auto = self.settings.mode == "auto"
        channels = block.shape[1]
        samples = np.ascontiguousarray(block.T).reshape(channels, -1, width)
        absolute = np.abs(samples)
        if channels == 1:
            bins = absolute[0]
        elif channels == 2:
            bins = np.maximum(absolute[0], absolute[1])
        else:
            bins = absolute.max(axis=0)
        maxima = bins.max(axis=1)
        gate = maxima[:, None] * .125 if auto else 10 ** (self.settings.threshold_db / 20)
        energy = np.einsum("cnt,cnt->cn", samples, samples, dtype=np.float64)
        rows = [maxima, (bins >= gate).argmax(axis=1), bins.argmax(axis=1), energy.mean(axis=0)]
        if auto and channels > 1:
            rows.extend(energy / width)
            rows.extend(absolute.max(axis=2))
        return np.array(rows, dtype=np.float32)

    def _ranges(self, summary: np.ndarray, check: Callable[[], None]) -> Iterator[tuple[int, int]]:
        env = summary[0]
        if self.settings.mode != "auto":
            for a, b, _ in _segments(env, self.settings, self.rate, self.hop, check):
                yield a, b
            return
        power = summary[3] / self.hop
        if len(self.tail):
            power[-1] = summary[3, -1] / len(self.tail)
        if len(power) < 2 or power.max() < 1e-12:
            return
        check()
        # Keep the all-channel RMS for sync, but allow a weak event isolated
        # in any channel to open the gate above that channel's own room tone.
        if len(summary) == 4:
            floor = _background(power, env)
            activity = power / floor
        else:
            channel_power, channel_peaks = np.split(summary[4:], 2)
            floor = np.zeros_like(power)
            activity = np.zeros_like(power)
            for lane, peaks in zip(channel_power, channel_peaks, strict=True):
                check()
                noise = _background(lane, peaks)
                floor += noise
                np.maximum(activity, lane / noise, out=activity)
            floor /= len(channel_power)
        bands = _join_spectra(self.band_chunks)
        if bands is None:
            bands = np.empty((4, 0), dtype=np.float32)
        stereo = _join_spectra(self.stereo_chunks)
        detail = _join_spectra(self.detail_chunks)
        yield from _automatic_segments(power, floor, activity, bands, stereo, detail, check)

    def takes(self, check: Callable[[], None] = lambda: None, *, offset: int = 0,
              skipped: list[tuple[int, int]] | None = None) -> list[Take]:
        if not self.frames:
            return []
        chunks = list(self.chunks)
        if len(self.tail):
            chunks.append(self._summarize(self.tail, len(self.tail)))
        summary = np.concatenate(chunks, axis=1) if len(chunks) > 1 else chunks[0]
        env, attacks, peaks, energy = summary[:4]
        minimum = 0 if self.settings.mode == "auto" else round(self.rate * self.settings.min_dur_ms / 1000)
        window = 20 if self.settings.mode == "auto" else 10
        result = []
        for a, b in self._ranges(summary, check):
            start, end = a * self.hop, min(self.frames, b * self.hop)
            if end - start < minimum:
                if skipped is not None:
                    skipped.append((offset + start, offset + end))
            else:
                idx = a + int(env[a:b].argmax())
                onset = _onset_bin(energy, a, b) if self.settings.mode == "auto" else a
                result.append(Take(offset + start, offset + end, offset + onset * self.hop + int(attacks[onset]),
                                   offset + idx * self.hop + int(peaks[idx]),
                                   offset + start + _rms_peak(energy[a:b], self.hop, end - start, window)))
        return result

    def regions(self, check: Callable[[], None] = lambda: None) -> DetectedRegions:
        return DetectedRegions(self.takes(check), self.frames)


def _selected_takes(reader: Any, events: list[Take], start: int, end: int,
                    hop: int, check: Callable[[], None]) -> Iterator[Take]:
    """Intersect full-file events with a selection. Only clipped edges need new peak positions."""
    for event in events:
        lo, hi = max(start, event.start), min(end, event.end)
        if lo >= hi:
            continue
        if lo == event.start and hi == event.end:
            yield event
            continue
        env, energy = _envelope(reader, lo, hi, hop, check)
        peak_bin = lo + int(env.argmax()) * hop
        reader.seek(peak_bin)
        block = reader.read(min(hop, hi - peak_bin), dtype="float32", always_2d=True)
        peak = peak_bin + int(np.abs(block).max(axis=1).argmax())
        onset = event.onset if lo <= event.onset < hi else lo
        yield Take(lo, hi, onset, peak, lo + _rms_peak(energy, hop, hi - lo, 20))


def detect_takes(path: str, settings: RegionSettings, check: Callable[[], None],
                 start: int = 0, end: int | None = None, *,
                 skipped: list[tuple[int, int]] | None = None,
                 detected: list[Take] | None = None) -> tuple[int, list[Take]]:
    detector = RegionDetector(settings)
    check()
    with sf.SoundFile(path) as reader:
        rate = reader.samplerate
        end = reader.frames if end is None else end
        if not 0 <= start < end <= reader.frames:
            raise ValueError("Invalid recording range.")
        if settings.mode == "auto" and detected is not None:
            hop = max(1, round(rate * .001))
            return rate, list(_selected_takes(reader, detected, start, end, hop, check))
        # Automatic selections inherit the source noise profile and analysis grid.
        first, last = (0, reader.frames) if settings.mode == "auto" else (start, end)
        reader.seek(first)
        while detector.frames < last - first:
            check()
            size = min(max(1, 262144 // reader.channels), last - first - detector.frames)
            block = reader.read(size, dtype="float32", always_2d=True)
            if len(block) != size or not np.isfinite(block).all():
                raise ValueError("Invalid or truncated audio.")
            detector.feed(block, rate)
        check()
        events = detector.takes(check, offset=first, skipped=skipped)
        if first != start or last != end:
            events = list(_selected_takes(reader, events, start, end, detector.hop, check))
        return rate, events


def analyze(path: str, p: Any, check: Callable[[], None]) -> dict:
    with sf.SoundFile(path) as reader:
        rate = reader.samplerate
        start = p.start_frame
        end = reader.frames if p.end_frame is None else p.end_frame
        if not 0 <= start < end <= reader.frames:
            raise ValueError("Invalid analysis range.")
        hop = max(1, round(rate * 0.002))
        env, energy = _envelope(reader, start, end, hop, check)
        gate = 10 ** (p.threshold_db / 20)
        candidates = []
        ranked = p.mode in ("continuous", "loop_candidate")
        for i, j, score in _segments(env, p, rate, hop, check):
            duration = 1000 * min((j - i) * hop, end - start - i * hop) / rate
            if duration < p.min_duration_ms or (p.max_duration_ms and duration > p.max_duration_ms):
                continue
            candidates.append((i, j, score))
            if not ranked and len(candidates) > p.limit + p.offset:
                break
        if ranked:
            candidates.sort(key=lambda row: -row[2])
        results = []
        for i, j, score in candidates[p.offset : p.offset + p.limit]:
            check()
            a, b = start + i * hop, min(end, start + j * hop)
            reader.seek(a)
            head = reader.read(min(b - a, hop), dtype="float32", always_2d=True)
            hits = np.flatnonzero(np.abs(head).max(axis=1) >= gate)
            onset = a + int(hits[0]) if len(hits) else a
            peak_bin = i + int(env[i:j].argmax())
            peak_start = start + peak_bin * hop
            reader.seek(peak_start)
            peaks = np.abs(reader.read(min(hop, b - peak_start), dtype="float32", always_2d=True)).max(axis=1)
            peak_frame = peak_start + int(peaks.argmax())
            reader.seek(peak_frame)
            data = reader.read(min(4096, b - peak_frame), dtype="float32", always_2d=True)
            spec = np.abs(np.fft.rfft(data * np.hanning(len(data))[:, None], axis=0)).sum(axis=1)
            centroid = float(np.dot(spec, np.fft.rfftfreq(len(data), 1 / rate)) / max(1e-12, float(spec.sum())))
            rms = math.sqrt(float(energy[i:j].sum()) / (b - a))
            floor = env[max(0, i - max(1, round(0.1 * rate / hop))) : i]
            results.append(
                dict(
                    start_frame=a,
                    end_frame=b,
                    onset_frame=onset,
                    peak_frame=peak_frame,
                    duration_sec=(b - a) / rate,
                    peak_dbfs=db(float(peaks.max())),
                    rms_dbfs=db(rms),
                    crest_factor_db=round(db(float(peaks.max())) - db(rms), 3),
                    pre_event_p10_dbfs=db(float(np.percentile(floor, 10))) if len(floor) else None,
                    peak_centroid_hz=round(centroid, 1),
                    **({"stability_score": score} if ranked else {}),
                )
            )
        return dict(
            regions=results,
            has_more=len(candidates) > p.offset + p.limit,
            sample_rate=rate,
            mode=p.mode,
            bin_frames=hop,
            background_p10_dbfs=db(float(np.percentile(env, 10))),
        )
