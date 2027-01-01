"""Verified batch transfer using the same clip boundaries and EQ as audition."""
import math
import os
import re
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np
import soundfile as sf
import soxr

from soundexplorer_core.analysis import loudness_blocks
from soundexplorer_core.loops import LoopReader, Program, check_source
from soundexplorer_core.metadata import (
    MetadataPatch,
    copy_wave_metadata_for_region,
    read_audio_metadata,
    read_wave_layout,
    restore_wave_layout,
    write_metadata,
)
from soundexplorer_core.monitor import Monitor, monitor_channels
from soundexplorer_core.processing import Processing, Processor
from soundexplorer_core.regions import export_audio_region
from soundexplorer_core.source_identity import same_file_version
from soundexplorer_core.studio import processing, validate_take

from .transfer_files import publish_new


@dataclass(frozen=True)
class ExportOptions:
    template: str = "{label}_{index}"
    rate: int = 0
    subtype: str = "Original"
    channels: str = "Original"
    gain_mode: str = "Original"
    target: float = -1
    eq: bool = True
    speed: bool = False
    reverse: bool = False
    pre: float = 0
    post: float = 0
    fade_in: float = 0
    fade_out: float = 0
    zero: bool = False
    metadata: str = "Keep"
    fields: str = "description, category, sub_category, cat_id, library"


PRESETS = {
    "Original": ExportOptions(),
    "Game SFX": ExportOptions(rate=48000, subtype="PCM_24", channels="Mono"),
    "Sound design": ExportOptions(subtype="FLOAT", speed=True, reverse=True),
    "Editing": ExportOptions(pre=100, post=250, eq=False),
}


def destination_name(template, take, index):
    fields = {"label": take.get("label") or Path(take["path"]).stem, "source": Path(take["path"]).stem,
              "group": take.get("group", ""), "index": f"{index:03d}", "start": str(take["start"]),
              "end": str(take["end"]), "rate": str(take["rate"])}
    if re.search(r"\{(?!label\}|source\}|group\}|index\}|start\}|end\}|rate\})", template):
        raise ValueError("Unknown naming token.")
    name = re.sub(r"\{(\w+)\}", lambda m: str(fields[m[1]]), template)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if not name or os.path.isreserved(name):
        raise ValueError("Invalid output filename.")
    return name + ".wav"


def _snap(reader, frame, low, high):
    radius = max(2, round(reader.samplerate * 0.005))
    start = max(low, frame - radius)
    reader.seek(start)
    data = reader.read(min(high, frame + radius) - start, dtype="float32", always_2d=True)
    if len(data) < 2:
        return frame
    crossings = np.flatnonzero((data[:-1, 0] * data[1:, 0]) <= 0) + 1
    if not len(crossings):
        return frame
    return int(start + crossings[np.argmin(abs(start + crossings - frame))])


def _source_blocks(reader, start, end, reverse, pad, cancelled, block_size=65536):
    """Supply circular guards for loop EQ/SRC, including periods smaller than the filter history."""
    width = end - start
    cursor = -pad
    while cursor < width + pad:
        if cancelled():
            raise InterruptedError
        offset = cursor % width
        remaining = width + pad - cursor
        count = min(block_size, remaining, width - offset)
        if reverse or cursor == -pad or pad:
            reader.seek(end - offset - count if reverse else start + offset)
        block = reader.read(count, dtype="float32", always_2d=True)
        if len(block) != count:
            raise EOFError("Audio ended early.")
        if count == width and count < 4096 and remaining >= 2 * count:
            block = np.tile(block, (min(block_size, remaining) // count, 1))
        cursor += len(block)
        yield block[::-1] if reverse else block, cursor == width + pad


def _render_blocks(path, start, end, rate, speed, reverse, settings, route, mask, cancelled, program=None, *, block_size=65536):
    with sf.SoundFile(path) as reader:
        processor = Processor(settings, reader.samplerate, reader.channels)
        channels = processor.channels
        index = 0
        if route.startswith("Channel "):
            index = int(route.split()[-1])
            if not 1 <= index <= channels:
                raise ValueError(f"{path.name} has no channel {index}.")
            channels = 1
        elif route in ("Mono", "Stereo"):
            channels = 1 if route == "Mono" else 2
        ratio = rate / speed
        pad = skip = 0
        if program:
            reader = LoopReader(reader, program)
            start, end = program.origin, program.origin + program.frames
            # Map one source period to an exact integer number of output frames.
            expected = round(program.frames * rate / (speed * reader.samplerate))
            ratio = reader.samplerate * expected / program.frames
            if abs(ratio - reader.samplerate) > 1e-6 or len(processor.sos):
                pad = max(4096, reader.samplerate // 4 if len(processor.sos) else 0)
                skip = round(pad * expected / program.frames)
        resampler = None
        if abs(ratio - reader.samplerate) > 1e-6:
            resampler = soxr.ResampleStream(reader.samplerate, ratio, channels, dtype="float32", quality="HQ")
        for data, last in _source_blocks(reader, start, end, reverse, pad, cancelled, block_size):
            block = processor.process(data)
            if index:
                block = block[:, index - 1:index]
            elif route in ("Mono", "Stereo"):
                block = monitor_channels(block, channels, Monitor(), mask)
            block = np.ascontiguousarray(block, dtype=np.float32)
            if resampler:
                block = resampler.resample_chunk(block, last=last)
            if program:
                trim = min(skip, len(block))
                skip -= trim
                block = block[trim:trim + expected]
                expected -= len(block)
            if len(block):
                yield block


def _measure(blocks, mode, rate, channels, channel_mask=0, *, expected=0):
    if mode == "LUFS":
        frames = 0
        audible = False

        def measured():
            nonlocal frames, audible
            for block in blocks:
                frames += len(block)
                if not audible:
                    audible = bool(np.any(block))
                yield block

        level = loudness_blocks(measured(), rate, channels, channel_mask, frames=expected)
        if audible and frames < round(rate * 0.4):
            raise ValueError("LUFS requires at least 400 ms. Use Peak for short clips.")
        return level
    peak = max((float(np.max(np.abs(block))) for block in blocks), default=0.0)
    return 20 * math.log10(peak) if peak else None


def export_take(take, directory, index, options, cancelled, *, publish=None):
    source = Path(take["path"])
    version = source.stat()
    info = sf.info(source)
    validate_take(take, info)
    program = Program.from_clip(take) if take.get("loop") else None
    if program:
        check_source(program.source, version)
        if take["loop"].get("bridge") is not None and options.gain_mode in ("Peak", "LUFS"):
            raise ValueError("Use Original or fixed Gain to preserve the shared transition level.")
        options = replace(options, pre=0, post=0, fade_in=0, fade_out=0, zero=False, eq=True, speed=True, reverse=True)
    rate = options.rate or info.samplerate
    speed = take["speed"] if options.speed else 1
    reverse = options.reverse and take["reverse"]
    start = max(0, take["start"] - round(info.samplerate * options.pre / 1000))
    end = min(info.frames, take["end"] + round(info.samplerate * options.post / 1000))
    if options.zero:
        with sf.SoundFile(source) as reader:
            if start:
                start = _snap(reader, start, 0, take["anchor"] + 1)
            if end < info.frames:
                end = _snap(reader, end, take["anchor"] + 1, info.frames)
    settings = processing(take) if options.eq else Processing()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / destination_name(options.template, take, index)
    def publish_output(tmp, want):
        return publish(tmp, want) if publish else publish_new(tmp, want, cancelled)[0]
    if (not program and options.subtype == "Original" and rate == info.samplerate and options.channels == "Original"
            and options.gain_mode == "Original" and not take["gain"] and not reverse and speed == 1
            and not options.fade_in and not options.fade_out and options.metadata == "Keep"):
        return export_audio_region(source, dest, start, end, processing=settings, source_stat=version,
                                   cancelled=cancelled, publish=publish_output).path

    layout = read_wave_layout(source) if info.format in ("WAVEX", "RF64") else None
    mask = int.from_bytes(layout[20:24], "little") if layout else 0
    channels = settings.channels(info.channels)
    if options.channels != "Original":
        channels = 2 if options.channels == "Stereo" else 1
    subtype = options.subtype
    if subtype == "Original":
        subtype = info.subtype if sf.check_format("WAV", info.subtype) else "PCM_24"
        if settings.active(info.channels):
            subtype = "FLOAT"
    expected = round((program.frames if program else end - start) * rate / (speed * info.samplerate))
    if not expected:
        raise ValueError("Clip too short for this rate.")
    fade_in, fade_out = (round(min(expected, rate * ms / 1000)) for ms in (options.fade_in, options.fade_out))

    def blocks():
        position = 0
        for block in _render_blocks(source, start, end, rate, speed, reverse, settings, options.channels, mask, cancelled, program):
            if fade_in or fade_out:
                x = np.arange(len(block)) + position
                if fade_in:
                    block = block * np.clip(x / fade_in, 0, 1)[:, None]
                if fade_out:
                    block = block * np.clip((expected - 1 - x) / fade_out, 0, 1)[:, None]
            position += len(block)
            yield block

    gain = take["gain"]
    if options.gain_mode == "Gain":
        gain += options.target
    elif options.gain_mode in ("LUFS", "Peak"):
        output_mask = mask if options.channels == "Original" and channels == info.channels else 0
        level = _measure(blocks(), options.gain_mode, rate, channels, output_mask, expected=expected)
        if level is not None:
            gain = options.target - level
    scale = 10 ** (gain / 20)
    preserve = layout and channels == info.channels and options.channels == "Original"
    with tempfile.TemporaryDirectory(dir=directory) as work:
        tmp = Path(work) / "audio.wav"
        with sf.SoundFile(tmp, "w", samplerate=rate, channels=channels, subtype=subtype,
                          format="WAVEX" if preserve else "WAV") as writer:
            for block in blocks():
                samples = block * scale
                if not np.isfinite(samples).all():
                    raise ValueError("Non-finite audio samples")
                if subtype.startswith("PCM") and np.max(np.abs(samples)) > 1.000001:
                    raise ValueError("PCM would clip. Lower gain or select 32-bit float.")
                writer.write(samples)
        if preserve:
            header = read_wave_layout(tmp)
            restore_wave_layout(tmp, header[:20] + layout[20:24] + header[24:])
        if options.metadata == "Keep" and info.format in ("WAV", "WAVEX", "RF64"):
            copy_wave_metadata_for_region(source, tmp, program.origin if program else start, cancelled=cancelled,
                                          rate_ratio=rate / info.samplerate)
        elif options.metadata == "Selected fields":
            tags = asdict(read_audio_metadata(source))
            selected = {key.strip(): tags.get(key.strip()) for key in options.fields.split(",")}
            patch = MetadataPatch.from_mapping(selected)
            if not patch.requested():
                raise ValueError("Select at least one supported metadata field.")
            result = write_metadata(tmp, patch)
            if not result.success:
                raise ValueError(result.error_message)
        actual = sf.info(tmp)
        if abs(actual.frames - expected) > (0 if program else 1) or (actual.samplerate, actual.channels, actual.subtype) != (rate, channels, subtype):
            raise ValueError("WAV verification failed.")
        if not same_file_version(version, source.stat()):
            raise ValueError("Source changed during export.")
        return publish_output(tmp, dest)
