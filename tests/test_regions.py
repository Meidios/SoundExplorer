from __future__ import annotations

import os
import struct
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core.regions import export_audio_region


def test_region_export_preserves_format_frames_channels_and_time_reference(tmp_path: Path) -> None:
    source = tmp_path / "source.wav"
    destination = tmp_path / "region.wav"
    frames = np.arange(4_000, dtype=np.int16)
    audio = np.column_stack((frames, -frames))
    sf.write(source, audio, 96_000, subtype="PCM_16")

    raw = bytearray(source.read_bytes())
    data_offset = raw.index(b"data")
    bext = bytearray(602)
    struct.pack_into("<Q", bext, 338, 1_000)
    chunk = b"bext" + struct.pack("<I", len(bext)) + bext
    raw[data_offset:data_offset] = chunk
    struct.pack_into("<I", raw, 4, len(raw) - 8)
    source.write_bytes(raw)

    result = export_audio_region(source, destination, 240, 1_240, block_frames=127)

    info = sf.info(destination)
    assert result.frames == info.frames == 1_000
    assert result.sample_rate == info.samplerate == 96_000
    assert result.channels == info.channels == 2
    assert result.subtype == info.subtype == "PCM_16"
    exported, _ = sf.read(destination, dtype="int16", always_2d=True)
    assert np.array_equal(exported, audio[240:1_240])
    output = destination.read_bytes()
    bext_offset = output.index(b"bext") + 8
    assert struct.unpack_from("<Q", output, bext_offset + 338)[0] == 1_240


def test_region_export_replace_failure_keeps_destination_and_cleans_temporary_file(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source.wav"
    destination = tmp_path / "region.wav"
    sf.write(source, np.zeros((1_000, 2), dtype=np.float32), 48_000, subtype="FLOAT")
    destination.write_bytes(b"existing")

    def fail_replace(_source, _destination):
        raise PermissionError("locked")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(PermissionError, match="locked"):
        export_audio_region(source, destination, 10, 100)

    assert destination.read_bytes() == b"existing"
    assert not list(tmp_path.glob("*.partial.wav"))


@pytest.mark.parametrize(
    "container,subtype,channels,mask",
    [
        ("WAVEX", "PCM_24", 6, 0x60F),  # side surrounds
        ("WAVEX", "PCM_24", 6, 0x3F),  # rear surrounds
        ("WAVEX", "FLOAT", 8, 0x63F),
        ("WAVEX", "PCM_32", 4, 0),  # discrete, no assigned speaker positions
        ("RF64", "PCM_24", 8, 0x63F),
    ],
)
def test_extensible_region_preserves_channel_layout_and_samples(tmp_path, container, subtype, channels, mask):
    src = tmp_path / ("音效.rf64" if container == "RF64" else "音效.wav")
    dst = tmp_path / "片段.wav"
    audio = (np.arange(65569 * channels, dtype=np.int32).reshape(-1, channels) % 4093 - 2046) << 12
    sf.write(src, audio, 48000, format=container, subtype=subtype)
    raw = bytearray(src.read_bytes())
    start = raw.index(b"fmt ") + 8
    struct.pack_into("<I", raw, start + 20, mask)
    if subtype == "PCM_32":
        struct.pack_into("<H", raw, start + 18, 20)
    bext = bytearray(602)
    struct.pack_into("<Q", bext, 338, 2**32 - 1)
    raw += struct.pack("<4sI", b"bext", len(bext)) + bext
    if container == "RF64":
        struct.pack_into("<Q", raw, raw.index(b"ds64") + 8, len(raw) - 8)
    else:
        struct.pack_into("<I", raw, 4, len(raw) - 8)
    src.write_bytes(raw)

    export_audio_region(src, dst, 7, 65558)

    out = dst.read_bytes()
    offset = out.index(b"fmt ") + 8
    assert out[offset : offset + 40] == raw[start : start + 40]
    assert struct.unpack_from("<Q", out, out.index(b"bext") + 8 + 338)[0] == 2**32 + 6
    assert sf.info(dst).format == "WAVEX" and sf.info(dst).subtype == subtype
    dtype = "float32" if subtype == "FLOAT" else "int32"
    assert np.array_equal(sf.read(dst, dtype=dtype)[0], sf.read(src, dtype=dtype)[0][7:65558])
    assert src.read_bytes() == raw


def test_export_rejects_lost_channel_mask_before_publishing(tmp_path, monkeypatch):
    from soundexplorer_core import regions

    src, dst = tmp_path / "source.wav", tmp_path / "saved.wav"
    sf.write(src, np.zeros((32, 6), np.float32), 48000, format="WAVEX", subtype="PCM_24")
    raw = bytearray(src.read_bytes())
    struct.pack_into("<I", raw, raw.index(b"fmt ") + 28, 0x60F)
    src.write_bytes(raw)
    dst.write_bytes(b"previous")
    monkeypatch.setattr(regions, "restore_wave_layout", lambda *args: None)
    with pytest.raises(RuntimeError, match="verification failed"):
        export_audio_region(src, dst, 1, 17)
    assert dst.read_bytes() == b"previous"
    assert not list(tmp_path.glob("*.partial.wav"))


def _surround_bwf(source: Path) -> np.ndarray:
    # 24-bit integers are left-aligned in libsndfile's int32 interface.
    rng = np.random.default_rng(913)
    samples = rng.integers(-(2**23), 2**23, size=(220_011, 6), dtype=np.int32) << 8
    sf.write(source, samples, 96_000, subtype="PCM_24")
    bext = bytearray(602)
    struct.pack_into("<Q", bext, 338, 2**32 - 10)
    xml = b"<BWFXML><PROJECT>Ambience</PROJECT></BWFXML>"
    with source.open("r+b") as stream:
        stream.seek(0, os.SEEK_END)
        for tag, body in ((b"bext", bext), (b"iXML", xml)):
            stream.write(struct.pack("<4sI", tag, len(body)))
            stream.write(body)
            if len(body) % 2:
                stream.write(b"\0")
        size = stream.tell()
        stream.seek(4)
        stream.write(struct.pack("<I", size - 8))
    return samples


@pytest.mark.parametrize("stage", ["export", "copy", "verify"])
def test_cancel_multiblock_surround_region_then_retry(tmp_path: Path, monkeypatch, stage: str) -> None:
    from soundexplorer_core import metadata

    source = tmp_path / "城市环境.wav"
    dest = tmp_path / "region.wav"
    audio = _surround_bwf(source)
    original = metadata.wave_data_sha256(source)
    dest.write_bytes(b"prior export")
    monkeypatch.setattr(metadata, "_BUFFER_SIZE", 65_536)
    calls = 0
    current = "export"
    copy = metadata._copy_exact
    verify = metadata.wave_data_sha256

    def observe_copy(*args, **kwargs):
        nonlocal current
        current = "copy"
        return copy(*args, **kwargs)

    def observe_verify(*args, **kwargs):
        nonlocal current
        current = "verify"
        return verify(*args, **kwargs)

    def cancel():
        nonlocal calls
        if current == stage:
            calls += 1
        return calls == 3

    with monkeypatch.context() as patch:
        patch.setattr(metadata, "_copy_exact", observe_copy)
        patch.setattr(metadata, "wave_data_sha256", observe_verify)
        with pytest.raises(InterruptedError):
            export_audio_region(source, dest, 131, 220_009, cancelled=cancel)
    assert current == stage and calls == 3
    assert dest.read_bytes() == b"prior export"
    assert set(tmp_path.iterdir()) == {source, dest}
    result = export_audio_region(source, dest, 131, 220_009)
    assert (result.frames, result.channels, result.sample_rate, result.subtype) == (219_878, 6, 96_000, "PCM_24")
    assert np.array_equal(sf.read(dest, dtype="int32")[0], audio[131:220_009])
    assert struct.unpack_from("<Q", metadata._read_chunk(dest, b"bext"), 338)[0] == 2**32 + 121
    assert metadata._read_chunk(dest, b"iXML") == metadata._read_chunk(source, b"iXML")
    assert metadata.wave_data_sha256(source) == original
    assert set(tmp_path.iterdir()) == {source, dest}


def test_region_rejects_mismatched_audio_during_metadata_verification(tmp_path: Path, monkeypatch) -> None:
    from soundexplorer_core import metadata

    source = tmp_path / "surround.wav"
    _surround_bwf(source)
    dest = tmp_path / "region.wav"
    monkeypatch.setattr(metadata, "wave_data_sha256", lambda *args, **kwargs: "mismatch")
    with pytest.raises(metadata.MetadataError, match="audio samples"):
        export_audio_region(source, dest, 1, 150_000)
    assert list(tmp_path.iterdir()) == [source]


def test_invalid_block_or_precancelled_region_does_not_open_media(tmp_path: Path) -> None:
    source = tmp_path / "offline.wav"
    dest = tmp_path / "transfer" / "region.wav"
    with pytest.raises(ValueError, match="Block size"):
        export_audio_region(source, dest, 0, 1000, block_frames=0)
    with pytest.raises(InterruptedError):
        export_audio_region(source, dest, 0, 1000, cancelled=lambda: True)
    assert not dest.parent.exists()


def test_rewritten_source_stops_explicit_export_before_replace(tmp_path, monkeypatch):
    source, dest = tmp_path / "source.wav", tmp_path / "existing.wav"
    samples = np.arange(2048, dtype=np.int16)
    sf.write(source, samples, 48000, subtype="PCM_16")
    dest.write_bytes(b"earlier delivery")
    stamp = source.stat().st_mtime_ns
    inspect = sf.info

    def modify_before_publication(path):
        info = inspect(path)
        if Path(path) != source:
            sf.write(source, -samples, 48000, subtype="PCM_16")
            os.utime(source, ns=(stamp, stamp + 2_000_000_000))
        return info

    monkeypatch.setattr(sf, "info", modify_before_publication)
    with pytest.raises(RuntimeError, match="Source changed"):
        export_audio_region(source, dest, 100, 1500)
    assert dest.read_bytes() == b"earlier delivery"
    assert set(tmp_path.iterdir()) == {source, dest}
