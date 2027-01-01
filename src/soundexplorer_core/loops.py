"""Sample-accurate, non-destructive loops. All positions are half-open source frames."""
from __future__ import annotations

import os
import random
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any

import numpy as np

from .source_identity import SourceIdentity

CURVES = ("Linear", "Equal power", "S-curve")


def crossfade_gains(curve: str, t: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Outgoing and incoming amplitudes at normalized positions in the overlap."""
    if curve == "Equal power":
        return np.cos(t * np.pi / 2), np.sin(t * np.pi / 2)
    if curve == "S-curve":
        t = t * t * (3 - 2 * t)
    return 1 - t, t


@dataclass(frozen=True)
class Loop:
    start: int
    end: int
    fade: int = 0
    curve: str = "Linear"
    bridge: int | None = None

    @property
    def origin(self) -> int:
        """Source frame at the beginning of the rendered period, after the overlap."""
        return self.start + self.fade

    @property
    def frames(self) -> int:
        return self.end - self.origin

    def validate(self, lower: int, upper: int) -> None:
        if not all(type(i) is int for i in (self.start, self.end, self.fade, lower, upper)):
            raise ValueError("Use whole source frames.")
        if not 0 <= lower <= self.start < self.end <= upper:
            raise ValueError("Loop is outside the selected range.")
        if self.curve not in CURVES or self.fade < 0 or self.fade == 1 or self.fade > self.frames:
            raise ValueError("Use zero fade or 2 frames to half the source range.")
        if self.bridge is not None:
            if self.fade < 2 or 2 * self.fade > self.frames:
                raise ValueError("Interchangeable loops need a fade of 2 frames to a third of the range.")
            if type(self.bridge) is not int or not lower <= self.bridge <= upper - 2 * self.fade:
                raise ValueError("Shared transition is outside the selected range.")

    def aligned(self, frames: int, lower: int, upper: int) -> Loop:
        width = frames + self.fade
        start = min(self.start, upper - width)
        result = replace(self, start=start, end=start + width)
        result.validate(lower, upper)
        return result

    def clip(self, take: dict, bounds: tuple[int, int], source: SourceIdentity) -> dict:
        self.validate(*bounds)
        data = dict(fade=self.fade, curve=self.curve, bridge=self.bridge, bounds=list(bounds), source=list(source))
        anchor = max(self.start, min(self.end - 1, take["anchor"]))
        return dict(take, start=self.start, end=self.end, anchor=anchor, loop=data)

    @classmethod
    def from_clip(cls, take: dict) -> Loop:
        data = take["loop"]
        loop = cls(take["start"], take["end"], data["fade"], data["curve"], data.get("bridge"))
        lo, hi = data["bounds"]
        if not 0 <= lo < hi <= take["frames"]:
            raise ValueError("Invalid loop source range.")
        loop.validate(lo, hi)
        return loop

    def read(self, reader: Any, position: int, count: int) -> np.ndarray:
        """Read a slice of one period. The physical join follows the last fade sample."""
        if position < 0 or count < 0 or position + count > self.frames:
            raise ValueError("Read outside loop.")
        result = read_frames(reader, self.origin + position, count)
        if not self.fade:
            return result
        if self.bridge is not None and self.bridge != self.start and position < self.fade:
            n = min(count, self.fade - position)
            shared = read_frames(reader, self.bridge + self.fade + position, n)
            result[:n] = self._blend(shared, result[:n], position)
        tail = self.frames - self.fade
        offset = max(0, tail - position)
        if offset < count:
            first = position + offset - tail
            head = self.start if self.bridge is None else self.bridge
            incoming = read_frames(reader, head + first, count - offset)
            result[offset:] = self._blend(result[offset:], incoming, first)
        return result

    def _blend(self, left: np.ndarray, right: np.ndarray, first: int) -> np.ndarray:
        t = np.arange(first, first + len(left), dtype=np.float64)[:, None] / (self.fade - 1)
        outgoing, incoming = crossfade_gains(self.curve, t)
        return (left * outgoing + right * incoming).astype(np.float32)


def read_frames(reader: Any, start: int, count: int) -> np.ndarray:
    reader.seek(start)
    block = reader.read(count, dtype="float32", always_2d=True)
    if len(block) != count or not np.isfinite(block).all():
        raise ValueError("Invalid or truncated loop source.")
    return block


def check_source(expected: SourceIdentity, stat: os.stat_result) -> None:
    if SourceIdentity.from_stat(stat) != expected:
        raise ValueError("Loop source changed. Reopen the recording and review the cuts.")


def clip_frames(take: dict) -> int:
    return take["end"] - take["start"] - (take.get("loop") or {}).get("fade", 0)


def clip_duration(take: dict) -> float:
    frames = clip_frames(take)
    if take.get("loop"):
        frames = round(frames / take["speed"])
    return frames / take["rate"]


@dataclass(frozen=True)
class Program:
    """Complete rendered periods before speed, direction or monitor processing."""
    loops: tuple[Loop, ...]
    source: SourceIdentity
    origin: int = 0
    shuffle_seed: int | None = None
    reverse: bool = False

    @property
    def rounds(self) -> int:
        # Virtual rounds keep the player seekable without queuing audio or rebuilding
        # the stream at a reshuffle. Only the orders of nearby rounds are cached.
        return 1 if self.shuffle_seed is None else 1 << 24

    @property
    def round_frames(self) -> int:
        return sum(loop.frames for loop in self.loops)

    @property
    def frames(self) -> int:
        return self.round_frames * self.rounds

    def order(self, number: int) -> tuple[int, ...]:
        """Indices in source order. The feeder and the playhead resolve the same round."""
        if self.shuffle_seed is None:
            return tuple(range(len(self.loops)))
        turn = self.rounds - 1 - number if self.reverse else number
        indices = _shuffled_order(len(self.loops), self.shuffle_seed, turn)
        if self.reverse:
            return tuple(len(indices) - 1 - i for i in reversed(indices))
        return indices

    @classmethod
    def from_clip(cls, take: dict) -> Program:
        loop = Loop.from_clip(take)
        return cls((loop,), SourceIdentity(*take["loop"]["source"]), loop.origin)


@lru_cache(maxsize=32)
def _shuffled_order(count: int, seed: int, turn: int) -> tuple[int, ...]:
    # Keep the selected loop first on entry. Later rounds may also join a loop to itself.
    rows = list(range(1 if turn == 0 else 0, count))
    random.Random(seed + turn).shuffle(rows)
    return (0, *rows) if turn == 0 else tuple(rows)


def preview_program(
    loops: list[Loop], source: SourceIdentity, reverse: bool, cursor: int | None = None, *, shuffle_seed: int | None = None,
) -> tuple[Program, int]:
    """Start at a source cursor in the first loop without shortening any period."""
    first = loops[0]
    program = Program(tuple(reversed(loops) if reverse else loops), source, shuffle_seed=shuffle_seed, reverse=reverse)
    base = program.frames - first.frames if reverse else 0
    if cursor is None:
        cursor = first.end - 1 if reverse else first.origin
    return program, base + max(0, min(cursor - first.origin, first.frames - 1))


class LoopReader:
    """Small seekable adapter for the player and the WAV renderer. Does not own the source."""
    def __init__(self, reader: Any, program: Program):
        self.reader = reader
        self.program = program
        self.samplerate = reader.samplerate
        self.channels = reader.channels
        self.frames = program.origin + program.frames
        self.position = program.origin

    def seek(self, position: int) -> None:
        self.position = position

    def read(self, count: int, *, dtype: str = "float32", always_2d: bool = True) -> np.ndarray:
        offset = self.position - self.program.origin
        if offset < 0 or count < 0 or not always_2d or dtype != "float32":
            raise ValueError("Invalid loop read.")
        blocks = []
        number, offset = divmod(offset, self.program.round_frames)
        while count and number < self.program.rounds:
            for index in self.program.order(number):
                loop = self.program.loops[index]
                if offset >= loop.frames:
                    offset -= loop.frames
                    continue
                n = min(count, loop.frames - offset)
                blocks.append(loop.read(self.reader, offset, n))
                self.position += n
                count -= n
                offset = 0
                if not count:
                    break
            number += 1
        if not blocks:
            return np.empty((0, self.channels), np.float32)
        return blocks[0] if len(blocks) == 1 else np.concatenate(blocks)

    def close(self) -> None:
        self.reader.close()
