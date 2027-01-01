"""Deterministic, editable Create results. Envelopes are in playback order."""
from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass

from .layers import composition, mapped_sync, mean_rate, play_rates, timeline
from .loops import clip_frames
from .source_identity import normalize_path

PARAMS = ("pitch", "offset", "gain", "pan", "tone")
PITCH_MODES = ("Playrate", "Pitch Shift")


@dataclass(frozen=True)
class Selection:
    """A set of whole groups or a set of layers inside one group. -1 is the group header."""
    group: int = 0
    layer: int = -1
    indices: frozenset[int] = frozenset({0})
    anchor: int = 0

    @property
    def groups(self) -> frozenset[int]:
        return self.indices if self.layer == -1 else frozenset({self.group})

    @property
    def rows(self) -> frozenset[int] | None:
        return None if self.layer == -1 else self.indices

    def click(self, group: int, layer: int = -1, *, ctrl: bool = False, shift: bool = False) -> Selection:
        header = layer == -1
        index = group if header else layer
        same = (self.layer == -1) if header else (self.layer >= 0 and group == self.group)
        anchor = index
        if same and shift:
            anchor = self.anchor
            span = frozenset(range(min(anchor, index), max(anchor, index) + 1))
            selected = self.indices | span if ctrl else span
        elif same and ctrl:
            selected = self.indices ^ {index} or self.indices
            if index not in selected:
                anchor = index = min(selected)
        else:
            selected = frozenset({index})
        return Selection(index if header else group, -1 if header else index, selected, anchor)

    def fit(self, groups: int, rows: int) -> Selection:
        limit = groups if self.layer == -1 else rows
        valid = frozenset(i for i in self.indices if i < limit)
        if not valid or (self.rows is not None and self.group >= groups):
            return self.click(min(self.group, groups - 1))
        anchor = min(self.anchor, limit - 1)
        if self.rows is None:
            return Selection(self.group if self.group in valid else max(valid), -1, valid, anchor)
        return Selection(self.group, self.layer if self.layer in valid else max(valid), valid, anchor)


def reverse_layer(item: dict) -> dict:
    """Mirror the sync frame in the audible period, preserving the layer's start time."""
    n = clip_frames(item)
    origin = item["end"] - n
    return dict(item, reverse=not item["reverse"], anchor=item["end"] - 1 - (item["anchor"] - origin) % n)


def vary(source: dict, controls: dict, seed: int, index: int) -> dict:
    """Sample each control independently so bypassing a control never rerolls the others."""
    item = dict(source)
    curves = dict(item.get("curves", {}))
    strength = controls["strength"] / 100
    for key in PARAMS:
        amount, points = controls["amounts"][key]
        if not amount or not strength or key in item.get("bypass", ()):
            continue
        rng = random.Random(f"{seed}:{index}:{key}")
        values = [round(rng.uniform(-amount, amount) * strength, 5) for _ in range(points)]
        if key == "offset":
            item[key] = min(10000., max(-10000., source[key] + values[0]))
        else:
            curves[key] = values
            if key == "pitch":
                item["pitch_mode"] = controls["pitch_mode"]
    return dict(item, curves=curves)


def variants(original: dict, controls: dict, *, locked: dict[int, dict] | None = None) -> list[dict]:
    """Preserve locked groups by their displayed number, with zero reserved for the original."""
    count = controls["count"]
    if not 1 <= count <= 128:
        raise ValueError("Choose 1 to 128 variations.")
    results = []
    for i in range(count):
        if locked and i + 1 in locked:
            results.append(locked[i + 1])
            continue
        seed = controls["seed"] + i
        items = [vary(item, controls, seed, j) for j, item in enumerate(original["layers"])]
        scene = dict(original, layers=items, seed=seed, alignment=None)
        timeline(scene)
        results.append(scene)
    return results


def _trim_aligned(scene: dict, seconds: float) -> None:
    """Share one playback window across the group, keeping each sync sample inside."""
    plan = timeline(scene)
    limit = round(seconds * scene["rate"])
    if plan.frames <= limit:
        return
    # Reserve room for both the buildup and release, reclaiming unused space.
    head = min(plan.anchor, max(limit // 2, limit - (plan.frames - plan.anchor)))
    for item, slot in zip(scene["layers"], plan.placements, strict=True):
        before = plan.anchor - slot.start
        after = slot.frames - before
        if before <= head and after <= limit - head:
            continue
        rates = play_rates(item)
        scale = scene["rate"] / (item["rate"] * item["speed"] * mean_rate(rates))
        pre, post = item["anchor"] - item["start"], item["end"] - 1 - item["anchor"]
        if item["reverse"]:
            pre, post = post, pre
        # A shortened rate envelope spans the new clip. Shorten only the
        # overflowing side and re-evaluate the resulting sync position.
        pre = min(pre, int(head / scale))
        post = min(post, max(0, int((limit - head) / scale) - 1))
        if len(rates) > 1:
            for _ in range(24):
                n = pre + post + 1
                frames = round(n * scale)
                left = round(mapped_sync(rates, pre / n) * frames)
                right = frames - left
                if left > head:
                    pre = int(pre * head / left)
                elif post and right > limit - head:
                    post = int(post * (limit - head) / right)
                else:
                    break
        if item["reverse"]:
            pre, post = post, pre
        item.update(start=item["anchor"] - pre, end=item["anchor"] + post + 1)


class ItemMatchError(ValueError):
    """The requested items cannot all be filled with different recordings."""


def _item_sources(pools: list[list[dict]], group: int, rng: random.Random | None) -> list[dict]:
    # Pools are de-duplicated by path. At most N-1 choices can be occupied by other rows.
    choices = []
    for pool in pools:
        n = min(len(pools), len(pool))
        choices.append(rng.sample(pool, n) if rng else [pool[(group + j) % len(pool)] for j in range(n)])
    owners: dict[str, int] = {}
    selected: list[dict] = [{} for _ in pools]

    def assign(row: int, visited: set[str]) -> bool:
        for item in choices[row]:
            key = normalize_path(item["path"])
            if key in visited:
                continue
            visited.add(key)
            # If the current owner has another option, move it rather than dropping this row.
            if key not in owners or assign(owners[key], visited):
                owners[key] = row
                selected[row] = item
                return True
        return False

    for row in sorted(range(len(pools)), key=lambda i: len(pools[i])):
        if not assign(row, set()):
            raise ItemMatchError("Each item needs a different recording.")
    return selected


def assemble(pool: list[dict], controls: dict, check: Callable[[], None], *,
             resolve: Callable[[dict, int, int], dict] | None = None,
             item_pools: list[list[dict]] | None = None,
             on_first_scene: Callable[[dict], None] | None = None,
             locked: dict[int, dict] | None = None) -> list[dict]:
    """Draw distinct recordings; Take choices are independent of parameter randomization."""
    count, size = controls["count"], controls["items"]
    if not 1 <= count <= 128 or not 2 <= size <= 8 or len(item_pools if item_pools is not None else pool) < size:
        raise ValueError("Not enough different sources for this layer count.")
    sync = controls.get("transient_sync", True)
    results = []
    for i in range(count):
        check()
        if locked and i in locked:
            results.append(locked[i])
            continue
        seed = controls["seed"] + i
        rng = random.Random(seed)
        if item_pools is not None:
            chosen = _item_sources(item_pools[:size], i, rng if controls["random"] else None)
        else:
            chosen = rng.sample(pool, size) if controls["random"] else [pool[(i * size + k) % len(pool)] for k in range(size)]
        layers = []
        for j, source in enumerate(chosen):
            if resolve:
                source = resolve(source, i, j)
            item = vary(source, controls, seed, j)
            reverse = rng.random() * 100 < controls["reverse"]
            item.update(reverse=reverse)
            if sync:
                item["offset"] = 0.
            else:
                offset = abs(item["offset"])
                if controls["trim"]:
                    offset = min(offset, max(0., controls["length"] * 1000 - 1))
                    length = max(.001, controls["length"] - offset / 1000)
                    frames = max(1, round(length * item["rate"] * mean_rate(play_rates(item))))
                    item["end"] = min(item["end"], item["start"] + frames)
                item.update(offset=offset, anchor=item["end"] - 1 if reverse else item["start"])
            layers.append(item)
        scene = composition(layers)
        scene.update(seed=seed, count=count)
        if sync and controls["trim"]:
            _trim_aligned(scene, controls["length"])
        timeline(scene)
        results.append(scene)
        if on_first_scene is not None:
            on_first_scene(scene)
            on_first_scene = None
    return results
