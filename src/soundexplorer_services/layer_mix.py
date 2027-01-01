"""One streaming stereo bus for the player, the mix WAV and time-aligned stems."""
import json
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path
from threading import Event

import numpy as np
import soundfile as sf

from soundexplorer_core.layers import audible, play_rates, timeline
from soundexplorer_core.loops import Program, check_source
from soundexplorer_core.metadata import read_wave_layout
from soundexplorer_core.source_identity import SourceIdentity, same_file_version
from soundexplorer_core.storage import is_network_path
from soundexplorer_core.studio import processing, validate_take

from .delivery import _render_blocks, destination_name
from .transfer_files import discard_transfer, publish_new

OUTPUTS = ("Mix + stems", "Mix", "Stems")
BLOCK = 8192


def _source_stat(item):
    path = Path(item["path"])
    try:
        stat = path.stat()
    except OSError as exc:
        raise ValueError(f"{path.name} is offline. Relink this layer.") from exc
    if "version" in item and list(SourceIdentity.from_stat(stat)) != item["version"]:
        raise ValueError(f"{path.name} changed. Review and relink this layer.")
    if item.get("loop"):
        check_source(Program.from_clip(item).source, stat)
    return stat


def inspect_source(item):
    stat = _source_stat(item)
    info = sf.info(Path(item["path"]))
    validate_take(item, info)
    return stat, info


def relink(item, path):
    """Explicit association only. Require the same source geometry, including loop handles."""
    path = Path(path)
    stat = path.stat()
    validate_take(item, sf.info(path))
    version = list(SourceIdentity.from_stat(stat))
    result = dict(item, path=str(path), version=version, database=None)
    if item.get("loop"):
        result["loop"] = dict(item["loop"], source=version)
    inspect_source(result)
    return result


class _Stream:
    """Allow a resampler's variable block length to straddle multiple mix blocks."""
    def __init__(self, blocks):
        self.blocks = blocks
        self.rest = np.empty((0, 2), np.float32)

    def fill(self, output):
        while len(output):
            if not len(self.rest):
                self.rest = next(self.blocks, None)
                if self.rest is None:
                    if len(output) > 1:
                        raise EOFError("Layer ended early.")
                    output.fill(0)  # soxr and round can disagree at half a frame.
                    self.rest = np.empty((0, 2), np.float32)
                    return
            n = min(len(output), len(self.rest))
            output[:n] = self.rest[:n]
            output = output[n:]
            self.rest = self.rest[n:]


def _open_layer(stack, item, scene, frames, cancelled):
    stat, info = inspect_source(item)
    path = Path(item["path"])
    program = Program.from_clip(item) if item.get("loop") else None
    layout = read_wave_layout(path) if info.format in ("WAVEX", "RF64") else None
    mask = int.from_bytes(layout[20:24], "little") if layout else 0
    rates = play_rates(item)
    speed = item["speed"] * (rates[0] if len(rates) == 1 else 1)
    size = min(BLOCK, max(64, int(BLOCK * item["rate"] * speed / scene["rate"])))
    blocks = _render_blocks(path, item["start"], item["end"], scene["rate"], speed, item["reverse"],
                            processing(item), "Stereo", mask, cancelled, program, block_size=size)
    stack.enter_context(closing(blocks))
    if item.get("curves"):
        from .layer_automation import automate

        blocks = automate(blocks, item, frames, scene["rate"], cancelled)
        stack.enter_context(closing(blocks))
    balance = 0 if "pan" in item.get("curves", {}) else item["pan"] / 100
    gain = 10 ** ((item["gain"] + scene["master"]) / 20)
    scale = np.array([min(1., 1 - balance), min(1., 1 + balance)], np.float32) * gain
    return _Stream(blocks), scale, stat


def mix_blocks(scene, cancelled=lambda: False, single=None):
    """Yield (mix, stems by original layer index), including silence before/after every voice."""
    plan = timeline(scene, single)
    items = scene["layers"]
    with ExitStack() as stack:
        streams = {}
        for i in audible(items, single):
            if cancelled():
                raise InterruptedError
            streams[i] = _open_layer(stack, items[i], scene, plan.placements[i].frames, cancelled)
        for cursor in range(0, plan.frames, BLOCK):
            if cancelled():
                raise InterruptedError
            end = min(plan.frames, cursor + BLOCK)
            mix = np.zeros((end - cursor, 2), np.float32)
            stems = {}
            for i, (stream, scale, stat) in streams.items():
                slot = plan.placements[i]
                start = max(cursor, slot.start)
                stop = min(end, slot.start + slot.frames)
                stem = np.zeros_like(mix)
                if stop > start:
                    section = stem[start - cursor:stop - cursor]
                    stream.fill(section)
                    section *= scale
                    mix += stem
                stems[i] = stem
                if end == plan.frames and not same_file_version(stat, Path(items[i]["path"]).stat()):
                    raise ValueError("Layer source changed during playback or export.")
            if not np.isfinite(mix).all():
                raise ValueError("Non-finite samples in layer mix.")
            yield mix, stems


class MixHeads:
    """Keep one stereo block per nearby group. Create edits replace scene snapshots."""
    LIMIT = 8

    def __init__(self, pool):
        self._pool = pool
        self._cancel = Event()
        self._future = None
        self._scenes = {}
        self._ready = {}

    def prepare(self, scenes):
        wanted = {id(scene): scene for scene in scenes[:self.LIMIT]}
        if wanted.keys() == self._scenes.keys():
            return
        self._cancel.set()
        if self._future is not None:
            self._future.cancel()
            self._future = None
        # Each job publishes only to its own dictionary, even if an old read finishes late.
        self._scenes = wanted
        self._ready = {key: self._ready[key] for key in wanted if key in self._ready}
        if len(self._ready) < len(wanted):
            self._cancel = Event()
            self._future = self._pool.submit(self._prepare, wanted, self._ready, self._cancel)

    @staticmethod
    def _prepare(scenes, ready, cancel):
        for key, scene in scenes.items():
            if cancel.is_set():
                return
            if key in ready:
                continue
            try:
                items = scene["layers"]
                if any(not items[i].get("version") or is_network_path(items[i]["path"]) for i in audible(items)):
                    continue
                with closing(mix_blocks(scene, cancel.is_set)) as blocks:
                    head, _ = next(blocks)
                if not cancel.is_set():
                    ready[key] = head
            except (OSError, ValueError, RuntimeError, EOFError, StopIteration):
                # Speculative work is optional. A real play reports any source failure.
                continue

    def get(self, scene):
        return self._ready.get(id(scene))


class MixSource:
    """A fresh reader per Player generation. All file access stays off the GUI thread."""
    channels = 2

    def __init__(self, scene, single=None, *, head=None):
        self.head = head if single is None else None
        self.scene = scene
        self.single = single
        self.frames = timeline(scene, single).frames
        self.samplerate = scene["rate"]
        self.peak = 0.
        self.error = ""

    def open(self, cancelled):
        return _MixReader(self, cancelled)


class _MixReader:
    def __init__(self, source, cancelled):
        self.source = source
        self.blocks = self._blocks(source, cancelled)
        self.stream = _Stream(self.blocks)
        self.position = 0

    @staticmethod
    def _blocks(source, cancelled):
        if source.head is not None:
            items = source.scene["layers"]
            for i in audible(items):
                if cancelled():
                    raise InterruptedError
                _source_stat(items[i])
            yield source.head
            if len(source.head) == source.frames:
                return
        with closing(mix_blocks(source.scene, cancelled, source.single)) as blocks:
            if source.head is not None:
                # Rebuild filter, resampler and pitch state while the head is playing.
                next(blocks)
            for mix, _ in blocks:
                yield mix

    def seek(self, frame):
        if frame != self.position:
            raise ValueError("Layer preview must start from the beginning.")

    def read(self, count, **kwargs):
        block = np.empty((count, 2), np.float32)
        try:
            self.stream.fill(block)
        except Exception as error:
            self.source.error = str(error)
            raise
        self.source.peak = max(self.source.peak, float(np.max(np.abs(block))))
        self.position += count
        return block

    def close(self):
        self.blocks.close()


def _write_scene(scene, files, subtype, cancelled):
    plan = timeline(scene)
    peak = 0.
    with ExitStack() as stack:
        writers = {i: stack.enter_context(sf.SoundFile(path, "w", scene["rate"], 2, subtype=subtype))
                   for i, path in files.items()}
        for mix, stems in mix_blocks(scene, cancelled):
            peak = max(peak, float(np.max(np.abs(mix))))
            for i, writer in writers.items():
                block = mix if i == "mix" else stems[i]
                if subtype != "FLOAT" and np.max(np.abs(block)) > 1:
                    raise ValueError("PCM would clip. Lower Master or select 32-bit float.")
                writer.write(block)
    for path in files.values():
        info = sf.info(path)
        if (info.frames, info.samplerate, info.channels, info.subtype) != (plan.frames, scene["rate"], 2, subtype):
            raise ValueError("Layer WAV verification failed.")
    return plan, peak


def export_layers(scenes, directory, name, output, subtype, worker):
    """Stage and verify the whole batch. A cancelled publication rolls back only our own files."""
    if not scenes or output not in OUTPUTS or subtype not in ("FLOAT", "PCM_24", "PCM_16"):
        raise ValueError("Select results and an output format.")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    name = Path(destination_name("{label}", dict(label=name, path="Layers", start=0, end=0, rate=0), 1)).stem
    published = []
    peak = 0.
    with tempfile.TemporaryDirectory(dir=directory) as work:
        root = Path(work)
        staged = []
        for index, scene in enumerate(scenes, 1):
            worker.check()
            prefix = f"{name}_{index:03d}"
            worker.progress.emit(index - 1, len(scenes), prefix)
            files = {}
            if output != "Stems":
                files["mix"] = root / f"{prefix}_Mix.wav"
            if output != "Mix":
                for i in audible(scene["layers"]):
                    files[i] = root / f"{prefix}_L{i + 1:02d}.wav"
            plan, level = _write_scene(scene, files, subtype, worker.isInterruptionRequested)
            peak = max(peak, level)
            staged.append((scene, files, plan, level))
        try:
            manifest = []
            for scene, files, plan, level in staged:
                rendered = {}
                for key, path in files.items():
                    result = publish_new(path, directory / path.name, worker.isInterruptionRequested)
                    published.append(result)
                    rendered[str(key) if key == "mix" else f"layer_{key + 1}"] = result[0].name
                manifest.append(dict(source_references=scene, rendered_wav=rendered, sync_frame=plan.anchor,
                                     frames=plan.frames, peak=level, subtype=subtype))
            report = root / f"{name}_Layers.json"
            report.write_text(json.dumps(manifest, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
            published.append(publish_new(report, directory / report.name, worker.isInterruptionRequested))
        except Exception:
            for path, version in reversed(published):
                discard_transfer(path, version)
            raise
    return [path for path, _ in published], peak
