"""Check a SoundExplorer WAV transfer against its source without writing either file."""

import argparse
import hashlib
import re
import struct
import sys
from pathlib import Path

import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from soundexplorer_core.metadata import _read_chunk, read_wave_layout
from soundexplorer_core.regions import same_file_version


def _bounds(source, output):
    pattern = re.escape(source.stem) + r"_([0-9]+)-([0-9]+)(?:_[1-9][0-9]*)?\.wav"
    match = re.fullmatch(pattern, output.name, re.IGNORECASE)
    if not match:
        raise ValueError("Expected <source stem>_<start>-<end>[_<number>].wav")
    return tuple(int(value) for value in match.groups())


def _check_metadata(source, output, start):
    layout = read_wave_layout(source)
    delivered = read_wave_layout(output)
    if (layout is None) != (delivered is None) or (
        layout and (layout[12:16] != delivered[12:16] or layout[18:] != delivered[18:])
    ):
        raise ValueError("WAVE channel layout, valid bits or subformat differs")
    mask = f"0x{struct.unpack_from('<I', layout, 20)[0]:X}" if layout else "absent"
    bext = _read_chunk(source, b"bext")
    reference = "absent"
    if bext is not None:
        if len(bext) < 346:
            raise ValueError("BWF time reference is incomplete")
        reference = struct.unpack_from("<Q", bext, 338)[0] + start
        if reference >= 2**64:
            raise ValueError("BWF time reference overflow")
        bext = bext[:338] + struct.pack("<Q", reference) + bext[346:]
    if _read_chunk(output, b"bext") != bext:
        raise ValueError(f"BWF metadata differs (expected time reference {reference})")
    xml = _read_chunk(source, b"iXML")
    if _read_chunk(output, b"iXML") != xml:
        raise ValueError("iXML differs")
    return f"mask={mask}, BWF={reference}, iXML={'identical' if xml is not None else 'absent'}"


def _check_samples(original, delivered, start, end):
    # libsndfile left-aligns integer PCM in int32. Never convert 32-bit PCM to float.
    dtype = {"FLOAT": "float32", "DOUBLE": "float64"}.get(original.subtype, "int32")
    original.seek(start)
    for frame in range(start, end, 65536):
        count = min(end - frame, 65536)
        expected = original.read(count, dtype=dtype, always_2d=True)
        actual = delivered.read(count, dtype=dtype, always_2d=True)
        if len(expected) != count or len(actual) != count:
            raise ValueError(f"Short read at source frame {frame}")
        different = expected != actual
        if different.any():
            offset, channel = divmod(int(different.argmax()), original.channels)
            raise ValueError(
                f"Sample differs at source frame {frame + offset}, output frame {frame + offset - start}, "
                f"channel {channel + 1}"
            )


def check_region(source, output, source_sha256=None):
    start, end = _bounds(source, output)
    before, delivered = source.stat(), output.stat()
    if source_sha256 is not None:
        with source.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != source_sha256.lower():
                raise ValueError("Source SHA256 differs from the pre-export digest")
    with sf.SoundFile(source) as original, sf.SoundFile(output) as region:
        if original.format not in {"WAV", "WAVEX", "RF64"} or original.subtype not in {
            "PCM_U8",
            "PCM_16",
            "PCM_24",
            "PCM_32",
            "FLOAT",
            "DOUBLE",
        }:
            raise ValueError("This check requires a PCM or floating-point WAVE source")
        if region.format not in {"WAV", "WAVEX"}:
            raise ValueError("Expected a WAV or WAVEX transfer")
        if not 0 <= start < end <= original.frames or region.frames != end - start:
            raise ValueError(
                f"Invalid frame range [{start}, {end}) for {original.frames} source and {region.frames} output frames"
            )
        for field in ("samplerate", "channels", "subtype"):
            expected, actual = getattr(original, field), getattr(region, field)
            if actual != expected:
                raise ValueError(f"{field} differs: expected {expected}, got {actual}")
        metadata = _check_metadata(source, output, start)
        _check_samples(original, region, start, end)
        report = (
            f"{output.name} [{start}, {end}), {region.frames} frames, {region.frames * region.channels} samples, "
            f"{region.samplerate} Hz, {region.channels} channels, {region.subtype}, {metadata}, "
            f"source SHA256={'verified' if source_sha256 else 'not supplied'}"
        )
    if not same_file_version(before, source.stat()) or not same_file_version(delivered, output.stat()):
        raise ValueError("A file changed during verification")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--source-sha256", help="SHA256 of the complete source recorded before export.")
    args = parser.parse_args(argv)
    try:
        report = check_region(args.source, args.output, args.source_sha256)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"FAIL {args.output.name}: {error}", file=sys.stderr)
        return 1
    print(f"PASS {report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
