"""Shared source-rate parametric EQ and stereo routing for audition and transfer."""

from dataclasses import dataclass
from math import cos, pi, sin, sqrt

import numpy as np

MODES = ("Bell", "Low Shelf", "High Shelf", "Low Cut", "High Cut", "Tilt")
CUTS = ("Low Cut", "High Cut")


@dataclass(frozen=True, slots=True)
class Band:
    hz: float
    gain: float = 0.0
    q: float = 1.0
    mode: str = "Bell"
    enabled: bool = True

    @property
    def active(self) -> bool:
        return self.enabled and (self.mode in CUTS or self.gain != 0)

    def coefficients(self, rate: int) -> tuple[float, ...]:
        # RBJ Audio EQ Cookbook, normalized SOS for both the plot and the audio path.
        if not self.active:
            return 1, 0, 0, 1, 0, 0
        omega = 2 * pi * min(self.hz, rate * 0.49) / rate
        cosine = cos(omega)
        alpha = sin(omega) / (2 * self.q)
        amplitude = 10 ** (self.gain / 40)
        if self.mode in CUTS:
            sign = -1 if self.mode == "Low Cut" else 1
            b0 = b2 = (1 - sign * cosine) / 2
            b1 = 2 * sign * b0
            a0, a1, a2 = 1 + alpha, -2 * cosine, 1 - alpha
        elif self.mode == "Bell":
            b0, b1, b2 = 1 + alpha * amplitude, -2 * cosine, 1 - alpha * amplitude
            a0, a1, a2 = 1 + alpha / amplitude, b1, 1 - alpha / amplitude
        else:
            # Tilt is a high shelf spanning -gain to +gain with unity at the pivot.
            if self.mode == "Tilt":
                amplitude *= amplitude
            scale = 1.0 if self.mode == "Tilt" else amplitude
            sign = -1 if self.mode == "Low Shelf" else 1
            plus, minus = amplitude + 1, amplitude - 1
            damping = 2 * sqrt(amplitude) * alpha
            numerator = plus + sign * minus * cosine
            denominator = plus - sign * minus * cosine
            b0, b2 = scale * (numerator + damping), scale * (numerator - damping)
            b1 = -2 * scale * (sign * minus + plus * cosine)
            a0, a2 = denominator + damping, denominator - damping
            a1 = 2 * (sign * minus - plus * cosine)
        return b0 / a0, b1 / a0, b2 / a0, 1, a1 / a0, a2 / a0


FLAT = (
    Band(80, q=0.71, mode="Low Cut", enabled=False),
    Band(350),
    Band(1600),
    Band(8000, q=0.71, mode="High Cut", enabled=False),
)


@dataclass(frozen=True, slots=True)
class Processing:
    bands: tuple[Band, ...] = ()
    channel: int = 0

    def channels(self, count: int) -> int:
        return 1 if count == 2 and self.channel else count

    def active(self, count: int) -> bool:
        return self.channels(count) != count or any(b.active for b in self.bands)


class Processor:
    """One instance per continuous stream. Delay samples survive block boundaries."""

    def __init__(self, settings: Processing, rate: int, channels: int):
        self.settings = settings
        self.channels = settings.channels(channels)
        self.sos = np.array([b.coefficients(rate) for b in settings.bands if b.active])
        if len(self.sos):
            from scipy.signal import sosfilt  # type: ignore[import-untyped]

            self.filter = sosfilt
            self.state = np.zeros((len(self.sos), 2, self.channels))

    def process(self, block: np.ndarray) -> np.ndarray:
        mode = self.settings.channel
        if mode and block.shape[1] == 2:
            block = block.mean(axis=1, keepdims=True) if mode == 3 else block[:, mode - 1 : mode]
        if len(self.sos):
            block, self.state = self.filter(self.sos, block, axis=0, zi=self.state)
            return block.astype(np.float32)
        return block
