"""Bounded random audition. Locks hold the current value, ranges offset a stable source."""
import math
import random
from dataclasses import dataclass, replace

from .processing import CUTS, Band


class Shuffle:
    def __init__(self) -> None:
        self.scope: object = None
        self.last: int | None = None
        self.remaining: list[int] = []

    def pick(self, scope: object, size: int, current: int | None, shuffle: bool) -> int | None:
        key = (scope, size, shuffle)
        if key != self.scope:
            self.scope = key
            self.remaining.clear()
            self.last = None
        if not size:
            return None
        avoid = self.last if self.last is not None else current
        if shuffle:
            if not self.remaining:
                self.remaining = list(range(size))
                random.shuffle(self.remaining)
            if len(self.remaining) > 1 and self.remaining[-1] == avoid:
                self.remaining[-1], self.remaining[0] = self.remaining[0], self.remaining[-1]
            choice = self.remaining.pop()
        else:
            avoid = current if current is not None else self.last
            choice = random.randrange(size - 1 if avoid is not None and size > 1 else size)
            if size > 1 and avoid is not None and choice >= avoid:
                choice += 1
        self.last = choice
        return choice


# title, units, lower/upper limits, initial range
PARAMETERS = {
    "pitch": ("Pitch", " st", -24, 24, -2, 2),
    "gain": ("Gain", " dB", -48, 24, -3, 0),
    "reverse": ("Reverse chance", " %", 0, 100, 0, 0),
    "eq": ("EQ gain per band", " dB", -18, 18, -2, 2),
}


def ranges(saved: object = None) -> dict[str, tuple[float, float, bool]]:
    result = {}
    for name, (_, _, low, high, a, b) in PARAMETERS.items():
        value = saved.get(name) if isinstance(saved, dict) else None
        if (isinstance(value, (tuple, list)) and len(value) == 3 and type(value[2]) is bool
                and all(type(n) in (int, float) and low <= n <= high for n in value[:2]) and value[0] <= value[1]):
            result[name] = (value[0], value[1], value[2])
        else:
            result[name] = (a, b, False)
    return result


@dataclass(frozen=True)
class Parameters:
    speed: float
    gain: float
    reverse: bool
    bands: tuple[Band, ...]
    eq: bool

    def rebase(self, applied: "Parameters", current: "Parameters") -> "Parameters":
        # Only a manually edited parameter gets a new baseline.
        return Parameters(
            current.speed if current.speed != applied.speed else self.speed,
            current.gain if current.gain != applied.gain else self.gain,
            current.reverse if current.reverse != applied.reverse else self.reverse,
            current.bands if current.bands != applied.bands else self.bands,
            current.eq if current.eq != applied.eq else self.eq,
        )

    def roll(self, current: "Parameters", settings: dict[str, tuple[float, float, bool]], *, rng=random) -> "Parameters":
        def offset(key: str) -> float:
            low, high, _ = settings[key]
            return round(rng.uniform(low, high), 2)

        speed = current.speed if settings["pitch"][2] else min(4., max(.01, self.speed * 2 ** (offset("pitch") / 12)))
        gain = current.gain if settings["gain"][2] else min(48., max(-120., self.gain + offset("gain")))
        reverse = current.reverse if settings["reverse"][2] else self.reverse ^ (rng.random() * 100 < settings["reverse"][1])
        if settings["eq"][2]:
            return Parameters(speed, gain, reverse, current.bands, current.eq)
        bands = tuple(
            replace(b, gain=min(18., max(-18., (b.gain if self.eq else 0.) + offset("eq"))))
            if b.enabled and b.mode not in CUTS else b if self.eq else replace(b, enabled=False)
            for b in self.bands
        )
        return Parameters(speed, gain, reverse, bands, self.eq or any(b.active for b in bands))

    @property
    def semitones(self) -> float:
        return 12 * math.log2(self.speed)
