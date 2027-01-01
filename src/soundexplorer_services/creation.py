"""Collect indexed sources and publish editable, directly playable compound Clips."""
import math
import random
import tempfile
from concurrent.futures import CancelledError
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import soundfile as sf

from soundexplorer_core.creation import ItemMatchError, assemble
from soundexplorer_core.events import TakeSettings, transient_anchor
from soundexplorer_core.layers import layer, source_key, timeline
from soundexplorer_core.source_identity import SourceIdentity, normalize_path, same_file_version
from soundexplorer_core.studio import recording
from soundexplorer_core.take_query import TakeFilter

from .delivery import destination_name
from .layer_mix import _write_scene, inspect_source, mix_blocks
from .search import SearchRequest, run_search
from .take_index import take_reader
from .transfer_files import discard_transfer, publish_new


class _NeedsAudio(Exception):
    """A newly drawn source needs worker I/O before this edit can be previewed."""


def _stage(worker, title):
    if (stage := getattr(worker, "stage", None)) is not None:
        stage.emit(title)


@dataclass
class CreateSources:
    request: SearchRequest
    trim: TakeSettings = TakeSettings()
    local: tuple | None = None
    pool: list = field(default_factory=list)
    cuts: dict = field(default_factory=dict)
    anchors: dict = field(default_factory=dict)
    item_pools: list[list[dict]] | None = None
    filters: tuple[TakeFilter | None, ...] = (None,)

    def _cuts(self, source, reader, check, take_filter):
        path, rate = source["path"], source["rate"]
        key = normalize_path(path)
        trim = self.trim
        edited = set()
        if (self.local and self.local[0] == key and self.local[1] == tuple(source["version"])
                and not take_filter):
            _, _, events, edited, trim = self.local
        else:
            detected_rate, events = reader.load(path, key)
            if detected_rate != rate:
                raise ValueError("Source changed during detection.")
        options = []
        for i, event in enumerate(events):
            if i % 256 == 0:
                check()
            if take_filter and not take_filter.accepts(event.start, event.end, rate):
                continue
            # Handles may include quiet gaps but never the next or previous strike.
            lo = events[i - 1].end if i else 0
            hi = events[i + 1].start if i + 1 < len(events) else source["frames"]
            if event in edited:
                lo, hi = event.start, event.end
            start, end, _ = trim.bounds(event, rate, lo, hi)
            options.append((start, end, event, i + 1 if len(events) > 1 else 0))
        if not options:
            if take_filter and take_filter.duration:
                raise ValueError("No matching takes")
            # Steady backgrounds and files without a confident event stay playable.
            return [(0, source["frames"], None, 0)]
        return options

    def build(self, controls, previous, worker=None, *, locked=None):
        """Try a memory-only preview first. Cache analysis separately from editable scenes."""
        check = worker.check if worker else lambda: None
        reader = None
        waveform = getattr(worker, "waveform", None)
        cached = previous.copy() if waveform is not None else previous
        preview_limit = getattr(worker, "preview_limit", 24)
        shown = set()

        def preview(item, key, peaks):
            if len(shown) < preview_limit and key not in shown:
                shown.add(key)
                waveform.emit(peaks[::-1] if item["reverse"] else peaks)

        def first_scene(scene):
            # Prime a pair after trimming, so even a long normalization pass
            # has two cuts to show. The card pass reuses both envelopes.
            for item in scene["layers"][:min(2, preview_limit)]:
                key = source_key(item)
                if key not in cached:
                    cached[key] = _thumbnail(item, worker)
                preview(item, key, cached[key])

        def resolve(source, group, row):
            nonlocal reader
            path = source["path"]
            take_filter = self.filters[row if self.item_pools is not None else 0]
            cut_key = path, take_filter
            if worker and (not row or cut_key not in self.cuts):
                worker.progress.emit(group, controls["count"], source["label"])
            if cut_key not in self.cuts:
                if not worker:
                    raise _NeedsAudio
                if reader is None:
                    cancel = SimpleNamespace(is_set=worker.isInterruptionRequested)
                    reader = stack.enter_context(take_reader(self.request, cancel))
                self.cuts[cut_key] = self._cuts(source, reader, check, take_filter)
            options = self.cuts[cut_key]
            if controls["random"]:
                choice = random.Random(f"{controls['seed'] + group}:{row}:take").choice(options)
            elif self.item_pools is not None:
                choice = options[group // len(self.item_pools[row]) % len(options)]
            else:
                choice = options[(group * controls["items"] + row) // len(self.pool) % len(options)]
            start, end, event, number = choice
            anchor = start
            if event and controls.get("transient_sync", True):
                key = path, event
                if key not in self.anchors:
                    if not worker:
                        raise _NeedsAudio
                    self.anchors[key] = transient_anchor(path, event, source["rate"], check)
                anchor = self.anchors[key]
            label = source["label"]
            if number:
                label += f" · Take {number}"
            return dict(source, start=start, end=end, anchor=anchor, label=label)

        _stage(worker, "Preparing sources")
        try:
            with ExitStack() as stack:
                scenes = assemble(self.pool, controls, check, resolve=resolve, item_pools=self.item_pools, locked=locked,
                                  on_first_scene=first_scene if waveform is not None else None)
        except _NeedsAudio:
            return None
        except CancelledError as error:
            raise InterruptedError from error
        if worker:
            return scenes, finish_sounds(scenes, controls, worker, cached, locked=locked,
                                         preview=preview if waveform is not None else None)
        if controls["normalize"] or any(source_key(i) not in previous for s in scenes for i in s["layers"]):
            return None
        return scenes, previous


def _source_pool(result, controls, worker, limit):
    rows = result.rows
    order = range(len(rows))
    if controls["random"]:
        # A partial Fisher-Yates shuffle avoids allocating a second copy of a large library.
        order = _shuffle(len(rows), random.Random(controls["seed"]))
    pool = []
    seen = set()
    for index in order:
        worker.check()
        path = rows[index]["path"]
        key = normalize_path(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            version = list(SourceIdentity.from_stat(Path(path).stat()))
            clip = recording(path, result.sources.get(key))
            pool.append(layer(clip, version))
        except (ValueError, OSError, sf.SoundFileError):
            continue
        if len(pool) >= limit:
            break
    return pool


def search_sounds(request, controls, worker, *, sources=None, item_queries=(), locked=None, previous=None):
    """Search each distinct query once, without modifying the List tab or its selection."""
    size = controls["items"]
    queries = item_queries or (request.text,)
    if not request.databases or any(not text.strip() for text in queries) or (item_queries and len(queries) != size):
        raise ValueError("Enter keywords and choose a library.")
    if sources is None:
        sources = CreateSources(request)
    cancel = SimpleNamespace(is_set=worker.isInterruptionRequested)
    pools, filters = {}, {}
    unavailable = set()
    hits = 0
    distinct = dict.fromkeys(queries)
    for index, text in enumerate(distinct):
        worker.check()
        worker.progress.emit(index, len(distinct), text)
        result = run_search(replace(request, text=text), cancel)
        worker.check()
        if not result:
            return [], {}, 0, ()
        slots = queries.count(text) if item_queries else size
        # Share the existing 512-recording budget across the item searches.
        limit = min(512 * slots // size, max(32, slots * controls["count"] * 2))
        pools[text] = _source_pool(result, controls, worker, limit)
        filters[text] = result.take_filter
        hits += len(result.rows)
        unavailable.update(result.unavailable)
        del result
    sources.filters = tuple(filters[text] for text in queries)
    if item_queries:
        sources.item_pools = [pools[text] for text in queries]
    else:
        sources.pool = pools[request.text]
        if len(sources.pool) < size:
            return [], {}, len(sources.pool), tuple(unavailable)
    try:
        scenes, peaks = sources.build(controls, previous or {}, worker, locked=locked)
    except ItemMatchError:
        return [], {}, 0, tuple(unavailable)
    return scenes, peaks, hits, tuple(unavailable)


def finish_sounds(scenes, controls, worker, previous, *, locked=None, preview=None):
    if controls["normalize"]:
        _stage(worker, "Normalizing groups")
        for i, scene in enumerate(scenes):
            if locked and i in locked:
                continue
            worker.progress.emit(i, len(scenes), scene["layers"][0]["label"])
            peak = max(float(np.max(np.abs(block))) for block, _ in mix_blocks(scene, worker.isInterruptionRequested))
            if peak > 1e-8:
                scene["master"] += -1 - 20 * math.log10(peak)
    _stage(worker, "Building waveforms")
    return thumbnails(scenes, worker, cached=previous, report=True, locked=locked, preview=preview)


def _shuffle(count, rng):
    swaps = {}
    for i in range(count):
        j = rng.randrange(i, count)
        value = swaps.get(j, j)
        swaps[j] = swaps.get(i, i)
        yield value


def _thumbnail(item, worker, bins=240):
    worker.check()
    before, _ = inspect_source(item)
    frames = item["end"] - item["start"]
    n = min(bins, frames)
    extrema = np.zeros((n, 2), np.float32)
    with sf.SoundFile(item["path"]) as reader:
        reader.seek(item["start"])
        for start in range(0, frames, 65536):
            worker.check()
            data = reader.read(min(65536, frames - start), dtype="float32", always_2d=True)
            if len(data) != min(65536, frames - start) or not np.isfinite(data).all():
                raise ValueError("Unexpected end of audio.")
            indexes = (start + np.arange(len(data))) * n // frames
            np.minimum.at(extrema[:, 0], indexes, data.min(axis=1))
            np.maximum.at(extrema[:, 1], indexes, data.max(axis=1))
    if not same_file_version(before, Path(item["path"]).stat()):
        raise ValueError("Source changed while reading the waveform.")
    return extrema / max(.001, float(np.max(abs(extrema))))


def thumbnails(scenes, worker, bins=240, *, cached=None, report=False, locked=None, preview=None):
    """Signed source envelopes for each distinct cut, with bounded memory for long recordings."""
    peaks = {}
    for index, scene in enumerate(scenes):
        if report:
            worker.progress.emit(index, len(scenes), scene["layers"][0]["label"])
        for item in scene["layers"]:
            worker.check()
            key = source_key(item)
            if key not in peaks:
                peaks[key] = cached[key] if cached and key in cached else _thumbnail(item, worker, bins)
            if preview is not None and not (locked and index in locked):
                preview(item, key, peaks[key])
    return peaks


def selected_mix(scene, rows):
    """Mask unselected layers without moving the origin or shortening any stem."""
    if rows is None:
        return scene
    plan = timeline(scene)
    layers = [dict(item, mute=i not in rows, solo=False, present=i in rows)
              for i, item in enumerate(scene["layers"])]
    return dict(scene, layers=layers, alignment=(plan.anchor, plan.frames - plan.anchor))


def render_stems(columns, directory, name, worker):
    """Publish aligned float stems for both file drags and confirmed REAPER transfers."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    published, clips = [], []
    try:
        with tempfile.TemporaryDirectory(dir=directory) as work:
            for column, (group, scene, rows) in enumerate(columns):
                worker.check()
                label = f"{name[:70]}_G{group:02d}"
                worker.progress.emit(column, len(columns), label)
                files = {i: Path(work) / f"{i}.wav" for i in rows}
                plan, _ = _write_scene(selected_mix(scene, rows), files, "FLOAT", worker.isInterruptionRequested)
                for lane, (row, path) in enumerate(files.items()):
                    worker.check()
                    source = scene["layers"][row]
                    stem = f"{label}_L{row + 1:02d}_{source.get('label', '')[:48]}"
                    filename = destination_name("{label}", dict(source, label=stem), 1)
                    output = publish_new(path, directory / filename, worker.isInterruptionRequested)
                    published.append(output)
                    clip = recording(output[0])
                    clip.update(column=column, lane=lane, anchor=min(plan.frames - 1, plan.anchor))
                    clips.append(clip)
        worker.check()
        return clips, published
    except Exception:
        for path, version in published:
            discard_transfer(path, version)
        raise


def render_compounds(scenes, directory, name, worker):
    """Keep the exact mixer snapshot next to a float mix that any existing Clip consumer can read."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    published, clips = [], []
    try:
        with tempfile.TemporaryDirectory(dir=directory) as work:
            for number, scene in enumerate(scenes, 1):
                worker.check()
                label = name if len(scenes) == 1 else f"{name}_{number:02}"
                worker.progress.emit(number - 1, len(scenes), label)
                filename = destination_name("{label}", dict(label=label, path="Mix", start=0, end=0, rate=0), 1)
                temp = Path(work) / "mix.wav"
                plan, _ = _write_scene(scene, {"mix": temp}, "FLOAT", worker.isInterruptionRequested)
                output = publish_new(temp, directory / filename, worker.isInterruptionRequested)
                published.append(output)
                clip = recording(output[0])
                clip.update(label=label, anchor=min(plan.frames - 1, plan.anchor), compound=scene)
                clips.append(clip)
        worker.check()
        return clips, published
    except Exception:
        for path, version in published:
            discard_transfer(path, version)
        raise
