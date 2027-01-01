from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import soundfile as sf  # type: ignore[import-untyped]

from .metadata import copy_wave_metadata_for_region, read_wave_layout, restore_wave_layout
from .processing import Processing, Processor
from .source_identity import same_file_version as same_file_version


@dataclass(frozen=True, slots=True)
class RegionExportResult:
    path: Path
    frames: int
    sample_rate: int
    channels: int
    subtype: str


def export_audio_region(
    source: str | Path,
    destination: str | Path,
    start_frame: int,
    end_frame: int,
    *,
    processing: Processing = Processing(),
    block_frames: int = 65_536,
    cancelled: Callable[[], bool] | None = None,
    source_stat: os.stat_result | None = None,
    publish: Callable[[Path, Path], Path] | None = None,
) -> RegionExportResult:
    """Stream a verified WAV. Explicit destinations replace by default.

    A drag job may supply the source version from before its own probe and a
    publisher that atomically takes a free name for the finished temporary file.
    """
    source_path = Path(source)
    destination_path = Path(destination)
    if block_frames <= 0:
        raise ValueError("Block size must be positive.")
    if cancelled and cancelled():
        raise InterruptedError("Transfer cancelled")
    if source_stat is None:
        source_stat = source_path.stat()
    source_info = sf.info(source_path)
    start = max(0, int(start_frame))
    end = min(int(end_frame), int(source_info.frames))
    if end <= start:
        raise ValueError("Region end must be greater than its start.")

    subtype = source_info.subtype if sf.check_format("WAV", source_info.subtype) else "PCM_24"
    processor = Processor(processing, source_info.samplerate, source_info.channels)
    if processing.active(source_info.channels):
        subtype = "FLOAT"
    layout = None
    if source_info.format in {"WAVEX", "RF64"} and processor.channels == source_info.channels and sf.check_format("WAVEX", subtype):
        layout = read_wave_layout(source_path)
    dtype = "float64" if subtype == "DOUBLE" else "float32"
    if subtype == "PCM_16":
        dtype = "int16"
    elif subtype in {"PCM_24", "PCM_32"}:
        dtype = "int32"

    destination_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(suffix=".partial.wav", dir=destination_path.parent)
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        remaining = end - start
        with sf.SoundFile(source_path) as reader:
            reader.seek(start)
            with sf.SoundFile(
                temporary_path,
                mode="w",
                samplerate=source_info.samplerate,
                channels=processor.channels,
                format="WAVEX" if layout else "WAV",
                subtype=subtype,
            ) as writer:
                while remaining:
                    if cancelled and cancelled():
                        raise InterruptedError("Transfer cancelled")
                    block = reader.read(min(block_frames, remaining), dtype=dtype, always_2d=True)
                    if len(block) == 0:
                        raise RuntimeError("Source ended before the requested region was exported.")
                    writer.write(processor.process(block))
                    remaining -= len(block)

        if cancelled and cancelled():
            raise InterruptedError("Transfer cancelled")
        if layout:
            if subtype != source_info.subtype:
                # The floating-point encoder owns the new format. Keep only the speaker mask.
                target = read_wave_layout(temporary_path)
                if target is None:
                    raise RuntimeError("Missing output channel layout")
                layout = target[:20] + layout[20:24] + target[24:]
            restore_wave_layout(temporary_path, layout)
        if source_info.format in {"WAV", "WAVEX", "RF64"}:
            copy_wave_metadata_for_region(source_path, temporary_path, start, cancelled=cancelled)

        exported = sf.info(temporary_path)
        expected_frames = end - start
        if (
            exported.frames != expected_frames
            or exported.samplerate != source_info.samplerate
            or exported.channels != processor.channels
            or exported.subtype != subtype
            or (layout and (read_wave_layout(temporary_path) or b"")[18:] != layout[18:])
        ):
            raise RuntimeError("Region export verification failed.")
        if not same_file_version(source_stat, source_path.stat()):
            raise RuntimeError("Source changed during export. Reload the file and retry.")
        if cancelled and cancelled():
            raise InterruptedError("Transfer cancelled")
        if publish is None:
            os.replace(temporary_path, destination_path)
        else:
            destination_path = publish(temporary_path, destination_path)
        # The verified file itself was renamed. No fallible work after publication.
        return RegionExportResult(
            destination_path, exported.frames, exported.samplerate, exported.channels, exported.subtype
        )
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
