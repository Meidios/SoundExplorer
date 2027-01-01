from __future__ import annotations

import hashlib
import json
import logging
import struct
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

import soundexplorer_core.metadata as metadata_module
from soundexplorer_core.metadata import (
    ASWG_NAMESPACE,
    MetadataPatch,
    copy_wave_metadata_for_region,
    read_aswg,
    read_audio_metadata,
    read_wave_index,
    wave_data_sha256,
    write_metadata,
)


def _chunk(chunk_id: bytes, body: bytes, declared_size: int | None = None) -> bytes:
    size = len(body) if declared_size is None else declared_size
    return struct.pack("<4sI", chunk_id, size) + body + (b"\0" if len(body) & 1 else b"")


def make_wave(path: Path, *, rf64: bool = False, ixml: bytes | None = None, bext: bytes | None = None) -> None:
    fmt = struct.pack("<HHIIHH", 1, 1, 48_000, 96_000, 2, 16)
    samples = struct.pack("<8h", -5, -4, -3, -2, 2, 3, 4, 5)
    chunks = _chunk(b"JUNK", b"odd") + _chunk(b"fmt ", fmt)
    if bext is not None:
        chunks += _chunk(b"bext", bext)
    if ixml is not None:
        chunks += _chunk(b"iXML", ixml)
    if rf64:
        ds64 = struct.pack("<QQQI", 12 + 8 + 28 + len(chunks) + 8 + len(samples) - 8, len(samples), 8, 0)
        body = _chunk(b"ds64", ds64) + chunks + _chunk(b"data", samples, 0xFFFFFFFF)
        path.write_bytes(b"RF64\xff\xff\xff\xffWAVE" + body)
    else:
        body = chunks + _chunk(b"data", samples)
        path.write_bytes(b"RIFF" + struct.pack("<I", len(body) + 4) + b"WAVE" + body)


def test_atomic_wave_write_preserves_audio_and_unknown_xml(tmp_path: Path) -> None:
    wave = tmp_path / "source.wav"
    ixml = (
        b'<?xml version="1.0"?><BWFXML xmlns:a="http://sce/aswg/ixml">'
        b'<a:ASWG schemaVersion="1.1"><a:category>OLD</a:category><a:vendorField>keep</a:vendorField></a:ASWG>'
        b'<OTHER>untouched</OTHER></BWFXML>'
    )
    make_wave(wave, ixml=ixml, bext=bytes(602))
    before_audio = wave_data_sha256(wave)

    result = write_metadata(
        wave,
        MetadataPatch(
            title="Door Slam",
            artist="MEI",
            description="Heavy metal door slam",
            category="DOOR",
            sub_category="Metal",
            cat_id="DRMetal",
            library="Production",
        ),
    )

    assert result.success, result.error_message
    assert wave_data_sha256(wave) == before_audio
    metadata = read_audio_metadata(wave)
    assert metadata.description == "Heavy metal door slam"
    assert metadata.category == "DOOR"
    assert metadata.sub_category == "Metal"
    assert metadata.cat_id == "DRMetal"
    assert metadata.library == "Production"
    assert metadata.title == "Door Slam"
    assert metadata.artist == "MEI"

    raw = wave.read_bytes()
    assert raw.index(b"JUNK") < raw.index(b"fmt ") < raw.index(b"bext") < raw.index(b"iXML") < raw.index(b"data")
    assert b"vendorField" in raw and b"keep" in raw and b"OTHER" in raw
    assert f'xmlns:aswg="{ASWG_NAMESPACE}"'.encode() in raw


def test_bext_rejects_non_ascii_without_modifying_source(tmp_path: Path) -> None:
    wave = tmp_path / "source.wav"
    make_wave(wave)
    before = hashlib.sha256(wave.read_bytes()).hexdigest()
    result = write_metadata(wave, MetadataPatch(description="中文"))
    assert not result.success
    assert "ASCII" in result.error_message
    assert hashlib.sha256(wave.read_bytes()).hexdigest() == before


def test_bext_allows_exactly_256_ascii_bytes(tmp_path: Path) -> None:
    wave = tmp_path / "source.wav"
    make_wave(wave)
    result = write_metadata(wave, MetadataPatch(description="x" * 256))
    assert result.success, result.error_message
    assert read_audio_metadata(wave).description == "x" * 256


def test_wave_replace_failure_keeps_original_file(tmp_path: Path, monkeypatch) -> None:
    wave = tmp_path / "source.wav"
    make_wave(wave, bext=bytes(602))
    before = hashlib.sha256(wave.read_bytes()).hexdigest()

    def fail_replace(_source, _destination):
        raise PermissionError("locked")

    monkeypatch.setattr(metadata_module.os, "replace", fail_replace)
    result = write_metadata(wave, MetadataPatch(description="Should not be published"))

    assert not result.success
    assert "locked" in result.error_message
    assert hashlib.sha256(wave.read_bytes()).hexdigest() == before
    assert not [path for path in tmp_path.iterdir() if path != wave]


def test_flac_metadata_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "source.flac"
    sf.write(path, np.zeros((1_000, 2), dtype=np.float32), 48_000, subtype="PCM_24")

    result = write_metadata(
        path,
        MetadataPatch(
            title="Metal Door",
            artist="MEI",
            description="Heavy close",
            category="DOOR",
            sub_category="Metal",
            cat_id="DRMetal",
            library="Production",
        ),
    )

    assert result.success, result.error_message
    reread = read_audio_metadata(path)
    assert reread.title == "Metal Door"
    assert reread.artist == "MEI"
    assert reread.description == "Heavy close"
    assert reread.category == "DOOR"
    assert reread.sub_category == "Metal"
    assert reread.cat_id == "DRMetal"
    assert reread.library == "Production"


def test_rf64_description_write_preserves_data(tmp_path: Path) -> None:
    wave = tmp_path / "source.wav"
    make_wave(wave, rf64=True)
    before = wave_data_sha256(wave)
    result = write_metadata(wave, MetadataPatch(description="RF64 test"))
    assert result.success, result.error_message
    assert wave.read_bytes()[:4] == b"RF64"
    assert wave_data_sha256(wave) == before


def test_wave_metadata_uses_one_file_handle(tmp_path: Path, monkeypatch) -> None:
    wave = tmp_path / "single-pass.wav"
    bext = bytearray(602)
    bext[:11] = b"Single pass"
    make_wave(
        wave,
        bext=bytes(bext),
        ixml=b'<BWFXML xmlns:a="http://sce/aswg/ixml"><a:ASWG schemaVersion="1.1">'
        b"<a:category>FOLEY</a:category></a:ASWG></BWFXML>",
    )
    original_open = Path.open
    opens = 0

    def counted_open(path: Path, *args, **kwargs):
        nonlocal opens
        if path == wave and (not args or args[0] == "rb"):
            opens += 1
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted_open)
    metadata = read_audio_metadata(wave)

    assert metadata.description == "Single pass"
    assert metadata.category == "FOLEY"
    assert opens == 1


def test_scan_wave_properties_match_decoder_and_include_trailing_tags(tmp_path: Path) -> None:
    for fmt, subtype, channels in (
        ("WAV", "PCM_U8", 1),
        ("WAV", "PCM_16", 2),
        ("WAV", "PCM_24", 2),
        ("WAV", "PCM_32", 2),
        ("WAV", "FLOAT", 2),
        ("WAV", "DOUBLE", 1),
        ("WAVEX", "PCM_24", 6),
        ("WAVEX", "FLOAT", 6),
        ("RF64", "PCM_24", 2),
    ):
        wave = tmp_path / f"{fmt}-{subtype}.wav"
        sf.write(wave, np.zeros((2400, channels)), 96000, format=fmt, subtype=subtype)
        _, info = read_wave_index(wave, wave.stat().st_size)
        assert info is not None
        decoded = sf.info(wave)
        assert (info.frames, info.samplerate, info.channels, info.subtype) == (
            decoded.frames,
            decoded.samplerate,
            decoded.channels,
            decoded.subtype,
        )

    wave = tmp_path / "tagged.wav"
    make_wave(wave, rf64=True, bext=b"Footstep".ljust(602, b"\0"))
    with wave.open("ab") as stream:
        stream.write(_chunk(b"iXML", b"<BWFXML><ASWG><category>FOLEY</category></ASWG></BWFXML>"))
    tags, info = read_wave_index(wave, wave.stat().st_size)
    assert info is not None and info.frames == 8
    assert tags == read_audio_metadata(wave)
    assert tags.description == "Footstep" and tags.category == "FOLEY"


def test_foleyforge_trailing_ixml_reads_without_writing(tmp_path: Path) -> None:
    wave = tmp_path / "unrelated.wav"
    make_wave(wave)
    xml = (
        b"<BWFXML><USER><CATEGORY>Other</CATEGORY><LIBRARY> FOLEY </LIBRARY></USER>"
        b"<UCS><CATID>WEAPArmr</CATID><CATEGORY>WEAPONS</CATEGORY>"
        b"<SUBCATEGORY>ARMOR</SUBCATEGORY></UCS></BWFXML>\0"
    )
    with wave.open("ab") as stream:
        stream.write(_chunk(b"iXML", xml))
    before = wave.read_bytes()
    metadata, info = read_wave_index(wave, len(before))
    assert info and info.frames == 8
    assert metadata == read_audio_metadata(wave)
    assert (metadata.category, metadata.sub_category, metadata.cat_id, metadata.library) == (
        "WEAPONS", "ARMOR", "WEAPArmr", "FOLEY",
    )
    assert read_aswg(wave) == {}
    assert wave.read_bytes() == before


def test_ucs_fallback_respects_aswg_txxx_and_clears(tmp_path: Path) -> None:
    wave = tmp_path / "mixed.wav"
    make_wave(
        wave,
        ixml=b'<BWFXML xmlns:a="http://sce/aswg/ixml" xmlns:v="urn:vendor">'
        b"<a:ASWG><a:category>ASWG</a:category></a:ASWG>"
        b"<v:UCS><CATEGORY>Old</CATEGORY><SUBCATEGORY>Old</SUBCATEGORY><CATID> </CATID></v:UCS>"
        b"<USER><CATID>WEAPArmr</CATID><LIBRARY>FOLEY</LIBRARY></USER></BWFXML>",
    )
    metadata_module._set_id3(wave, MetadataPatch(category="ID3", sub_category="ARMOR"), wave=True)
    tags = read_audio_metadata(wave)
    assert (tags.category, tags.sub_category, tags.cat_id, tags.library) == ("ASWG", "ARMOR", "WEAPArmr", "FOLEY")
    result = write_metadata(wave, MetadataPatch(library=""))
    assert result.success, result.error_message
    tags = read_audio_metadata(wave)
    assert tags.library == "" and tags.cat_id == "WEAPArmr"


def test_scan_leaves_compressed_wave_timing_to_decoder(tmp_path: Path) -> None:
    wave = tmp_path / "compressed.wav"
    sf.write(wave, np.zeros(4000), 8000, subtype="ULAW")
    _, info = read_wave_index(wave, wave.stat().st_size)
    assert info is None


def test_reads_legacy_aswg_variants(tmp_path: Path) -> None:
    wave = tmp_path / "legacy.wav"
    make_wave(
        wave,
        ixml=b"<BWFXML><ASWG><FX_CATEGORY>FOLEY</FX_CATEGORY><sub_category>Cloth</sub_category>"
        b"<category_id>FLYClth</category_id><SoundEffectsLibrary>Legacy</SoundEffectsLibrary></ASWG></BWFXML>",
    )
    assert read_aswg(wave) == {
        "category": "FOLEY",
        "sub_category": "Cloth",
        "cat_id": "FLYClth",
        "library": "Legacy",
    }


def test_region_metadata_adjusts_time_reference(tmp_path: Path) -> None:
    source = tmp_path / "source.wav"
    destination = tmp_path / "region.wav"
    bext = bytearray(602)
    struct.pack_into("<Q", bext, 338, 1_000)
    make_wave(source, bext=bytes(bext), ixml=b"<BWFXML><NOTE>keep</NOTE></BWFXML>")
    make_wave(destination)
    before = wave_data_sha256(destination)
    copy_wave_metadata_for_region(source, destination, 240)
    assert wave_data_sha256(destination) == before
    raw = destination.read_bytes()
    bext_offset = raw.index(b"bext") + 8
    assert struct.unpack_from("<Q", raw, bext_offset + 338)[0] == 1_240
    assert b"<NOTE>keep</NOTE>" in raw

def test_scan_keeps_independent_tags_and_strict_edit_reads(tmp_path, caplog):
    from soundexplorer_services.workers import AudioDatabase, Scanner

    caplog.set_level(logging.INFO)
    media = tmp_path / "input"
    media.mkdir()
    for i in range(12):
        wave = media / f"confidential-{i}.wav"
        if i % 2:
            make_wave(wave, ixml=b"<BWFXML><ASWG><category>FOLEY</category></ASWG></BWFXML>",
                      bext="脚步".encode().ljust(602, b"\0"))
        else:
            make_wave(wave, ixml=b"<BWFXML>bad & tag</BWFXML>", bext=b"Valid".ljust(602, b"\0"))
        before = wave.read_bytes()
        with pytest.raises(metadata_module.MetadataError):
            read_audio_metadata(wave)
        assert wave.read_bytes() == before
    db = AudioDatabase(str(tmp_path / "index.db"))
    with closing(db.conn):
        Scanner([str(media)], db).run()
        assert db.get_by_path(str(media / "confidential-0.wav"))["descr"] == "Valid"
        indexed = db.get_by_path(str(media / "confidential-1.wav"))
        assert indexed["descr"] == "脚步" and indexed["category"] == "FOLEY"
    logs = [r.message for r in caplog.records if r.message.startswith("Scan metrics ")]
    assert len(logs) == 1 and "confidential" not in caplog.text
    metrics = json.loads(logs[0].split(" metrics ")[1])
    assert metrics["metadata_issues"] == {"ixml_invalid": 6, "bext_non_ascii": 6}
    assert metrics["failed"] == 0 and metrics["updated"] == 12
