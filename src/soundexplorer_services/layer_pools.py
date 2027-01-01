"""Resolve saved layer bindings on a worker, without changing the workspace search."""
import math
import random
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import soundfile as sf

from soundexplorer_core.events import RegionSettings, TakeSettings, detect_takes
from soundexplorer_core.layers import MODES, generate, source_key, with_source
from soundexplorer_core.loops import clip_frames
from soundexplorer_core.source_identity import SourceIdentity, normalize_path, same_file_version
from soundexplorer_core.storage import AudioFilters
from soundexplorer_core.studio import recording

from .layer_mix import inspect_source
from .search import SearchRequest, run_search

KINDS = ("Clips", "Same file Take", "Same query", "Search", "Library", "UCS", "Same category",
         "Collection", "Similar", "Contrast", "Space")


@dataclass
class PoolContext:
    databases: tuple
    clips: list
    collections: dict
    settings: dict
    workspace: str | None = None
    take_cache: Path | None = None


def _rms(clip, check):
    """Measure the actual unprocessed cut, including short Takes that have no integrated LUFS."""
    with sf.SoundFile(clip["path"]) as reader:
        reader.seek(clip["start"])
        remaining = clip["end"] - clip["start"]
        energy = 0.
        while remaining:
            check()
            count = min(remaining, 32768)
            data = reader.read(count, always_2d=True)
            if len(data) != count or not np.isfinite(data).all():
                raise ValueError("Cannot measure clip RMS.")
            energy += float(np.square(data).sum())
            remaining -= count
        return 10 * math.log10(max(1e-12, energy / ((clip["end"] - clip["start"]) * reader.channels)))


def _events(clip, context, worker, predicate=None):
    settings = TakeSettings.from_config(context.settings)
    rate, events = detect_takes(clip["path"], RegionSettings.from_config(context.settings), worker.check)
    for event in events:
        if predicate and not predicate.accepts(event.start, event.end, rate):
            continue
        start, end, anchor = settings.bounds(event, rate, 0, clip["frames"])
        yield dict(clip, start=start, end=end, anchor=anchor, label=f"{Path(clip['path']).stem} · {event.start}")


def _same_file(item, context, worker):
    if item.get("loop"):
        takes = [clip for clip in context.clips if clip.get("loop")
                 and normalize_path(clip["path"]) == normalize_path(item["path"])]
    else:
        takes = list(_events(item, context, worker))
    takes.sort(key=lambda clip: (clip["start"] <= item["start"], clip["start"]))
    return takes


def _request(item, pool, context, cancel):
    kind = pool["kind"]
    paths = tuple(pool.get("databases", context.databases))
    if not paths or not set(paths).issubset(context.databases):
        raise ValueError("Bound library unavailable.")
    query = SearchRequest(paths, workspace=context.workspace, region_settings=RegionSettings.from_config(context.settings),
                          take_cache=context.take_cache, weights=context.settings.get("similarity_weights"))
    if kind == "Same query":
        filters = AudioFilters.restore(pool.get("filters"))
        marked = pool.get("favorites")
        bounds = pool.get("reference_bounds")
        return replace(
            query,
            text=pool["text"],
            folder=pool.get("folder", ""),
            collection=pool.get("paths"),
            favorites=None if marked is None else frozenset(marked),
            filters=filters,
            segment=bool(pool.get("segment", False)),
            segment_deduplicate=bool(pool.get("segment_deduplicate", True)),
            reference=pool.get("reference"),
            reference_bounds=tuple(bounds) if isinstance(bounds, (list, tuple)) and len(bounds) == 2 else None,
            external_reference=bool(pool.get("external_reference", False)),
            weights=pool.get("weights"),
        )
    if kind == "UCS":
        if not pool["text"].strip():
            raise ValueError("Enter a UCS CatID.")
        return replace(query, filters=AudioFilters(cateid=pool["text"].strip()))
    if kind == "Same category":
        original = run_search(replace(query, collection=(item["path"],)), cancel)
        if not original or not original.rows:
            raise ValueError("Source is not indexed in this library.")
        row = original.rows[0]
        if row["cateid"]:
            return replace(query, filters=AudioFilters(cateid=row["cateid"]))
        if not row["category"]:
            raise ValueError("Source has no category.")
        return replace(query, filters=AudioFilters(category=row["category"], subcategory=row["subcategory"] or ""))
    if kind == "Collection":
        paths = context.collections.get(pool.get("collection"), ())
        return replace(query, collection=tuple(paths))
    if kind == "Space":
        return replace(query, collection=tuple(pool.get("paths", ())))
    if kind in ("Similar", "Contrast"):
        return replace(query, reference=item["path"], reference_bounds=(item["start"], item["end"]),
                       external_reference=True)
    if kind in ("Search", "Library"):
        return replace(query, text=pool["text"])
    raise ValueError("Choose a layer pool.")


def _candidates(item, pool, context, worker, rng):
    kind = pool["kind"]
    if kind == "Same file Take":
        yield from _same_file(item, context, worker)
        return
    if kind == "Clips":
        words = pool["text"].casefold().split()
        clips = [clip for clip in context.clips if (pool.get("bin") is None or clip.get("bin") == pool["bin"])
                 and all(word in f"{clip['label']} {clip['path']} {clip.get('tags', '')}".casefold() for word in words)]
        rng.shuffle(clips)
        yield from clips
        return
    cancel = SimpleNamespace(is_set=worker.isInterruptionRequested)
    query = _request(item, pool, context, cancel)
    result = run_search(query, cancel)
    worker.check()
    if not result:
        return
    rows = result.rows
    if kind == "Contrast":
        order = reversed(range(len(rows)))
    elif kind == "Similar":
        order = range(len(rows))
    else:
        order = list(range(len(rows)))
        rng.shuffle(order)
    for index in order:
        worker.check()
        row = rows[index]
        key = normalize_path(row["path"])
        if key == normalize_path(item["path"]) or not math.isfinite(row.get("distance", 0)):
            continue
        try:
            clip = recording(row["path"], result.sources[key])
            if result.take_filter:
                yield from _events(clip, context, worker, result.take_filter)
            else:
                yield clip
        except InterruptedError:
            raise
        except (ValueError, RuntimeError, OSError):
            continue


def resolve(item, context, worker, seed, *, takes=False, limit=64):
    """Keep a bounded selection of qualified sources. A missing binding never expands into all files."""
    pool = item["pool"]
    if takes:
        pool = dict(pool, kind="Same file Take")
    if pool["kind"] in ("Similar", "Contrast"):
        limit = min(limit, 12)
    try:
        original, _ = inspect_source(item)
        rms = _rms(item, worker.check) if pool["level"] else None
        length = clip_frames(item) / item["rate"]
        seen = {source_key(item)}
        found = []
        for clip in _candidates(item, pool, context, worker, random.Random(seed)):
            worker.check()
            if source_key(clip) in seen:
                continue
            seen.add(source_key(clip))
            if pool["duration"] and abs(clip_frames(clip) / clip["rate"] - length) > length * pool["duration"] / 100:
                continue
            try:
                stat, _ = inspect_source(clip)
                if rms is not None and abs(_rms(clip, worker.check) - rms) > pool["level"]:
                    continue
                found.append(with_source(item, clip, list(SourceIdentity.from_stat(stat))))
            except InterruptedError:
                raise
            except (OSError, ValueError, RuntimeError):
                continue
            if len(found) == limit:
                break
        if not same_file_version(original, Path(item["path"]).stat()):
            raise ValueError("Source changed during search.")
        return found, "" if found else f"{pool['kind']} · No other online match within duration and RMS limits."
    except InterruptedError:
        raise
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        worker.check()
        return [], str(exc)


def variations(preset, context, worker):
    pools = {}
    warnings = []
    if preset["mode"] != MODES[0]:
        for i, item in enumerate(preset["layers"]):
            if item["locked"] or not item["vary"]:
                continue
            worker.progress.emit(i, len(preset["layers"]), f"Layer {i + 1} · {item['label']}")
            choices, message = resolve(item, context, worker, preset["seed"] + i, takes=preset["mode"] in MODES[1:3],
                                       limit=max(64, preset["count"]))
            pools[i] = choices
            if message:
                warnings.append(f"L{i + 1} · {message}")
    batch = generate(preset, pools, worker.check)
    if len(batch) < preset["count"]:
        warnings.append(f"Kept {len(batch)} of {preset['count']}. Check duplicates, duration and play chance.")
    return batch, warnings
