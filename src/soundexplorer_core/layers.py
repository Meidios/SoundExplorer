"""Frame placement and deterministic variation of a small set of independent Clips."""
from __future__ import annotations

import math
import random
from dataclasses import asdict, dataclass
from pathlib import Path

from .loops import clip_frames
from .processing import FLAT, Processing
from .random_audition import PARAMETERS, Parameters, ranges
from .source_identity import normalize_path
from .studio import processing, validate_take

RULES = {
    **PARAMETERS,
    "offset": ("Offset", " ms", -10000, 10000, 0, 0),
    "pan": ("Pan", " %", -100, 100, 0, 0),
    "chance": ("Play chance", " %", 0, 100, 100, 100),
}
MODES = ("Parameters only", "Next Take", "Random Take", "Layer pools")
PARAM_KEYS = ("speed", "gain", "reverse", "processing", "offset", "pan")


def layer(clip: dict, version: list[int] | None, settings=None) -> dict:
    validate_take(clip)
    rules = {**ranges(settings), "offset": (0, 0, False), "pan": (0, 0, False), "chance": (100, 100, False)}
    result = dict(clip, version=version, offset=0., pan=0., mute=False, solo=False, locked=False,
                  vary=True, present=True, rules=rules, pool=dict(kind="Clips", text="", duration=0., level=0.))
    result["base"] = {k: result[k] for k in PARAM_KEYS}
    return result


def composition(layers: list[dict]) -> dict:
    if not 2 <= len(layers) <= 8:
        raise ValueError("Select 2 to 8 Clips.")
    return dict(layers=layers, seed=1, count=8, mode=MODES[0], unique=True, duration=0.,
                master=-6., lead=0., tail=0., rate=48000)


def with_source(item: dict, clip: dict, version: list[int]) -> dict:
    """Keep mixer and random controls. Replace only the source and its cuts."""
    result = dict(item)
    for key in ("path", "database", "start", "end", "anchor", "frames", "rate", "channels", "label", "loop",
                "id", "bin", "position"):
        result.pop(key, None)
        if key in clip:
            result[key] = clip[key]
    result.setdefault("label", Path(clip["path"]).stem)
    if result["channels"] != 2:
        result["processing"] = dict(item["processing"], channel=0)
        result["base"] = dict(item["base"], processing=dict(item["base"]["processing"], channel=0))
    validate_take(result)
    return dict(result, version=version)


def _parameters(values: dict) -> Parameters:
    bands = processing(values).bands
    return Parameters(values["speed"], values["gain"], values["reverse"], bands or FLAT, bool(bands))


def roll_layer(item: dict, rng: random.Random, only: str | None = None) -> dict:
    if item["locked"] or not item["vary"]:
        return item
    rules = {k: (a, b, lock or (only is not None and only != k)) for k, (a, b, lock) in item["rules"].items()}
    base = item["base"]
    values = _parameters(base).roll(_parameters(item), rules, rng=rng)
    result = dict(item, speed=values.speed, gain=values.gain, reverse=values.reverse)
    if not rules["eq"][2]:
        result["processing"] = asdict(Processing(values.bands if values.eq else (), processing(item).channel))
    for key, limit in (("pan", 100), ("offset", 10000)):
        low, high, locked = rules[key]
        if not locked:
            value = round(base[key] + rng.uniform(low, high), 2)
            result[key] = min(limit, max(-limit, value))
    if not rules["chance"][2]:
        probability = rng.uniform(rules["chance"][0], rules["chance"][1])
        result["present"] = rng.random() * 100 < probability
    return result


def audible(items: list[dict], single: int | None = None) -> list[int]:
    if single is not None:
        return [single]
    solo = any(item["solo"] for item in items)
    return [i for i, item in enumerate(items) if item["present"] and not item["mute"] and (not solo or item["solo"])]


@dataclass(frozen=True)
class Placement:
    start: int
    frames: int


@dataclass(frozen=True)
class Timeline:
    anchor: int
    frames: int
    placements: tuple[Placement, ...]


def play_rates(item: dict) -> tuple[float, ...]:
    """Rate knots at equal intervals of output time. Pitch Shift keeps the duration."""
    if item.get("pitch_mode") != "Playrate":
        return (1.,)
    return tuple(2 ** (pitch / 12) for pitch in item.get("curves", {}).get("pitch", (0,)))


def mean_rate(rates: tuple[float, ...]) -> float:
    if len(rates) == 1:
        return rates[0]
    return (sum(rates) - .5 * (rates[0] + rates[-1])) / (len(rates) - 1)


def mapped_sync(rates: tuple[float, ...], position: float) -> float:
    """Invert the integrated piecewise-linear rate at the source sync point."""
    remaining = position * mean_rate(rates) * (len(rates) - 1)
    for i, (a, b) in enumerate(zip(rates, rates[1:])):
        area = (a + b) / 2
        if remaining <= area:
            t = 2 * remaining / (a + math.sqrt(max(0., a * a + 2 * (b - a) * remaining)))
            return (i + t) / (len(rates) - 1)
        remaining -= area
    return 1.


def timeline(scene: dict, single: int | None = None) -> Timeline:
    rate = scene["rate"]
    active = audible(scene["layers"], single)
    if not active:
        raise ValueError("No audible layers. Check Mute, Solo and play chance.")
    slots = []
    for item in scene["layers"]:
        validate_take(item)
        n = clip_frames(item)
        # In a loop the head is folded onto the last fade frames.
        anchor = (item["anchor"] - (item["end"] - n)) % n
        if item["reverse"]:
            anchor = n - 1 - anchor
        rates = play_rates(item)
        scale = rate / (item["rate"] * item["speed"] * mean_rate(rates))
        frames = round(n * scale)
        if frames < 1:
            raise ValueError("Clip too short for the selected speed and rate.")
        sync = round(anchor * frames / n) if item.get("loop") else round(anchor * scale)
        if len(rates) > 1:
            sync = round(mapped_sync(rates, anchor / n) * frames)
        slots.append(Placement(round(rate * item["offset"] / 1000) - min(frames - 1, sync), frames))
    before = max(0, max(-slots[i].start for i in active)) + round(rate * scene["lead"] / 1000)
    after = max(1, max(slots[i].start + slots[i].frames for i in active)) + round(rate * scene["tail"] / 1000)
    if single is None and scene.get("alignment"):
        head, tail = scene["alignment"]
        before = max(before, head)
        after = max(after, tail)
    return Timeline(before, before + after, tuple(Placement(p.start + before, p.frames) for p in slots))


def align_batch(scenes: list[dict]) -> list[dict]:
    """Use a common origin and end without cutting early transients or late releases."""
    plans = [timeline(dict(s, alignment=None)) for s in scenes if audible(s["layers"])]
    if not plans:
        return scenes
    bounds = [max(p.anchor for p in plans), max(p.frames - p.anchor for p in plans)]
    return [dict(scene, alignment=bounds) for scene in scenes]


def source_key(item: dict) -> tuple:
    return normalize_path(item["path"]), item["start"], item["end"]


def signature(scene: dict) -> tuple:
    """Bucket tiny audible-parameter changes. Muted layers and the seed do not define a new sound."""
    keys = []
    for i in audible(scene["layers"]):
        item = scene["layers"][i]
        settings = processing(item)
        bands = tuple((b.mode, b.hz, b.q, round(b.gain * 2)) for b in settings.bands if b.active)
        loop = item.get("loop") or {}
        keys.append((source_key(item), item["anchor"], loop.get("fade"), loop.get("curve"), loop.get("bridge"),
                     round(math.log2(item["speed"]) * 120), round(item["gain"] * 4), item["reverse"],
                     round(item["offset"]), round(item["pan"] / 2), settings.channel, bands, item.get("pitch_mode"),
                     tuple((key, tuple(vals)) for key, vals in sorted(item.get("curves", {}).items()))))
    return tuple(keys)


def generate(preset: dict, pools: dict[int, list[dict]], check=lambda: None) -> list[dict]:
    """Draw independently from the preset. Each result carries the exact final parameters and draw seed."""
    count = preset["count"]
    if not 1 <= count <= 128 or preset["mode"] not in MODES:
        raise ValueError("Choose a mode and 1 to 128 results.")
    original = timeline(preset).frames
    seen = set()
    results = []
    for attempt in range(count * 16):
        check()
        seed = (preset["seed"] + attempt) % (2 ** 31)
        rng = random.Random(seed)
        items = []
        for i, item in enumerate(preset["layers"]):
            choices = pools.get(i)
            if item["vary"] and not item["locked"] and preset["mode"] != MODES[0] and choices:
                item = choices[attempt % len(choices)] if preset["mode"] == MODES[1] else rng.choice(choices)
            items.append(item if choices == [] else roll_layer(item, rng))
        if not audible(items):
            continue
        scene = dict(preset, layers=items, seed=seed)
        if preset["duration"] and abs(timeline(scene).frames - original) > original * preset["duration"] / 100:
            continue
        if preset["unique"]:
            key = signature(scene)
            if key in seen:
                continue
            seen.add(key)
        results.append(scene)
        if len(results) == count:
            break
    return align_batch(results)
