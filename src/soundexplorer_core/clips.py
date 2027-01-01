"""Immutable, revision-checked source frame ranges. No paths in public data."""

from dataclasses import asdict, dataclass
from typing import Any
from uuid import uuid4


def handle(prefix: str) -> str:
    return prefix + "_" + uuid4().hex


class RequestError(ValueError):
    """Safe to display to a local agent."""


@dataclass(frozen=True)
class AudioClip:
    clip_id: str
    asset_id: str
    start_frame: int
    end_frame: int
    anchor_frame: int
    sample_rate: int
    channels: int
    label: str
    revision: int
    loop: dict | None = None
    processing: dict | None = None
    speed: float = 1.0
    gain: float = 0.0
    reverse: bool = False

    def public(self) -> dict:
        return dict(asdict(self), duration_sec=(self.end_frame - self.start_frame) / self.sample_rate)


def make_clip(p: Any, asset_id: str, info: Any, region: dict | None = None, old: AudioClip | None = None) -> AudioClip:
    rate = info.samplerate
    a, b = (old.start_frame, old.end_frame) if old else (0, info.frames)
    if region:
        a, b = region["start_frame"], region["end_frame"]
    if old and p.revision != old.revision:
        raise RequestError("Clip changed. Check the current revision.")
    for key in ("start", "end"):
        frame, sec = getattr(p, key + "_frame"), getattr(p, key + "_sec")
        if frame is not None and sec is not None:
            raise RequestError("Specify a boundary in frames or seconds, not both.")
        value = round(rate * sec) if sec is not None else frame
        if value is not None:
            if key == "start":
                a = value
            else:
                b = value
    if not 0 <= a < b <= info.frames:
        raise RequestError("Invalid source range.")
    anchor = p.anchor_frame
    if anchor is None:
        snap = getattr(p, "snap_to", "start")
        if snap != "start":
            if not region:
                raise RequestError("Onset or peak requires a region.")
            anchor = region[snap + "_frame"]
        else:
            anchor = old.anchor_frame if old and old.anchor_frame != old.start_frame else a
    a = max(0, a - round(rate * p.pre_roll_ms / 1000))
    b = min(info.frames, b + round(rate * p.post_roll_ms / 1000))
    if not a <= anchor < b:
        raise RequestError("Specify an anchor within the adjusted clip.")
    return AudioClip(
        old.clip_id if old else handle("clip"),
        asset_id,
        a,
        b,
        anchor,
        rate,
        info.channels,
        p.label or (old.label if old else ""),
        old.revision + 1 if old else 1,
    )
