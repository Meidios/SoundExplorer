from __future__ import annotations

import hashlib
import io
import os
import shutil
import struct
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import BinaryIO, Iterator

from mutagen.flac import FLAC
from mutagen.id3 import COMM, ID3, TIT2, TPE1, TXXX
from mutagen.mp3 import MP3
from mutagen.wave import WAVE

from .source_identity import same_file_version

ASWG_NAMESPACE = "http://sce/aswg/ixml"
ASWG_SCHEMA_VERSION = "1.1"
_ASWG_FIELDS = {
    "keywords": "keywords",
    "category": "category",
    "sub_category": "subCategory",
    "cat_id": "catId",
    "library": "library",
}
_TXXX_FIELDS = {
    "keywords": "Keywords",
    "category": "FXCategory",
    "sub_category": "FXSubCategory",
    "cat_id": "FXCategoryID",
    "library": "SoundEffectsLibrary",
}
_BUFFER_SIZE = 8 * 1024 * 1024


class MetadataError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class AudioMetadata:
    path: str
    title: str = ""
    artist: str = ""
    description: str = ""
    category: str = ""
    sub_category: str = ""
    cat_id: str = ""
    library: str = ""
    raw: dict[str, str] = field(default_factory=dict)
    has_artwork: bool = False
    keywords: str = ""
    index_issues: tuple[str, ...] = field(default=(), compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class MetadataPatch:
    title: str | None = None
    artist: str | None = None
    description: str | None = None
    category: str | None = None
    sub_category: str | None = None
    cat_id: str | None = None
    library: str | None = None
    keywords: str | None = None

    @staticmethod
    def field_name(key: str) -> str:
        aliases = {"descr": "description", "subcategory": "sub_category", "cateid": "cat_id"}
        return aliases.get(key, key)

    @classmethod
    def from_mapping(cls, fields: dict[str, object]) -> "MetadataPatch":
        values: dict[str, str | None] = {}
        valid = set(cls.__dataclass_fields__)
        for source_name, value in fields.items():
            name = cls.field_name(source_name)
            if name in valid and value is not None:
                values[name] = str(value)
        return cls(**values)

    def requested(self) -> dict[str, str]:
        return {name: value for name, value in asdict(self).items() if value is not None}


@dataclass(frozen=True, slots=True)
class MetadataWriteResult:
    path: str
    success: bool
    written_fields: tuple[str, ...] = ()
    metadata: AudioMetadata | None = None
    error_code: str = ""
    error_message: str = ""
    source_stat: os.stat_result | None = None
    warning: str = ""


@dataclass(frozen=True, slots=True)
class RiffChunk:
    chunk_id: bytes
    data_offset: int
    declared_size: int
    effective_size: int


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _riff_chunks(stream: BinaryIO) -> Iterator[RiffChunk]:
    header = stream.read(12)
    if len(header) != 12 or header[:4] not in (b"RIFF", b"RF64", b"BW64") or header[8:] != b"WAVE":
        raise MetadataError("The file is not a supported RIFF/RF64 WAVE file.")
    data_size: int | None = None
    while True:
        chunk_header = stream.read(8)
        if not chunk_header:
            break
        if len(chunk_header) != 8:
            raise MetadataError("The WAVE file has a truncated chunk header.")
        chunk_id, declared_size = struct.unpack("<4sI", chunk_header)
        data_offset = stream.tell()
        effective_size = declared_size
        if chunk_id == b"ds64":
            prefix = stream.read(min(declared_size, 28))
            if len(prefix) < min(declared_size, 28):
                raise MetadataError("The RF64 ds64 chunk is truncated.")
            if len(prefix) >= 16:
                data_size = struct.unpack_from("<Q", prefix, 8)[0]
            stream.seek(data_offset)
        elif declared_size == 0xFFFFFFFF:
            if chunk_id != b"data" or data_size is None:
                raise MetadataError("Unsupported RF64 chunk size table.")
            effective_size = data_size
        yield RiffChunk(chunk_id, data_offset, declared_size, effective_size)
        stream.seek(data_offset + effective_size + (effective_size & 1))


def _extensible_format(stream: BinaryIO) -> tuple[int, bytes] | None:
    for chunk in _riff_chunks(stream):
        if chunk.chunk_id != b"fmt ":
            continue
        body = stream.read(min(40, chunk.effective_size))
        if body[:2] != b"\xfe\xff":
            return None
        if len(body) != 40 or struct.unpack_from("<H", body, 16)[0] < 22:
            raise MetadataError("Incomplete WAVEFORMATEXTENSIBLE header.")
        return chunk.data_offset, body
    return None


def read_wave_layout(path: Path) -> bytes | None:
    """Read only the fixed WAVEFORMATEXTENSIBLE fields, including a zero speaker mask."""
    with path.open("rb") as stream:
        header = _extensible_format(stream)
        return header[1] if header else None


def restore_wave_layout(temporary: Path, original: bytes) -> None:
    """Keep the source layout on a compatible, still-private region export."""
    with temporary.open("r+b") as stream:
        target = _extensible_format(stream)
        if not target:
            raise MetadataError("Region export lost its extensible WAVE format.")
        offset, body = target
        # Compare channels, rate, frame alignment, sample container and codec.
        # The encoder owns the byte rate and cbSize. Do not copy source offsets.
        if body[2:8] != original[2:8] or body[12:16] != original[12:16] or body[24:28] != original[24:28]:
            raise MetadataError("Incompatible region channel format.")
        if body[18:] != original[18:]:
            stream.seek(offset + 18)
            stream.write(original[18:])  # valid bits, speaker mask, subformat GUID


def _read_chunk(path: Path, target: bytes) -> bytes | None:
    with path.open("rb") as stream:
        for chunk in _riff_chunks(stream):
            if chunk.chunk_id == target:
                stream.seek(chunk.data_offset)
                data = stream.read(chunk.effective_size)
                if len(data) != chunk.effective_size:
                    raise MetadataError(f"The {target.decode('ascii', 'replace')} chunk is truncated.")
                return data
    return None


def read_bext_description(path: str | Path) -> str:
    return _parse_bext_description(_read_chunk(Path(path), b"bext"))


def _parse_bext_description(body: bytes | None) -> str:
    if body is None:
        return ""
    if len(body) < 256:
        raise MetadataError("The BWF bext chunk is shorter than its Description field.")
    value = body[:256].split(b"\0", 1)[0]
    try:
        return value.decode("ascii").rstrip()
    except UnicodeDecodeError as error:
        raise MetadataError("The BWF Description contains non-ASCII bytes.") from error


def _parse_ixml(body: bytes | None) -> tuple[ET.Element, dict[str, str]]:
    if body:
        try:
            root = ET.fromstring(body.rstrip(b"\0"))
        except ET.ParseError as error:
            raise MetadataError(f"The iXML chunk is not valid XML: {error}") from error
    else:
        root = ET.Element("BWFXML")

    official: ET.Element | None = None
    legacy: ET.Element | None = None
    for element in root.iter():
        if _local_name(element.tag).casefold() != "aswg":
            continue
        if element.tag.startswith(f"{{{ASWG_NAMESPACE}}}"):
            official = element
            break
        if legacy is None:
            legacy = element
    selected = official if official is not None else legacy
    result: dict[str, str] = {}
    if selected is not None:
        normalized = {
            _local_name(child.tag).casefold().replace("_", ""): (child.text or "").strip()
            for child in selected.iter()
            if child is not selected
        }
        for field_name, xml_name in _ASWG_FIELDS.items():
            keys = {xml_name.casefold(), xml_name.casefold().replace("_", "")}
            if field_name == "cat_id":
                keys.update(("categoryid", "fxcategoryid"))
            elif field_name == "sub_category":
                keys.update(("subcategory", "fxsubcategory"))
            elif field_name == "category":
                keys.add("fxcategory")
            elif field_name == "library":
                keys.add("soundeffectslibrary")
            for key in keys:
                if normalized.get(key):
                    result[field_name] = normalized[key]
                    break
            else:
                # A cleared ASWG field must not resurrect a vendor's older UCS value.
                if xml_name.casefold() in normalized:
                    result[field_name] = ""
    return root, result


def _vendor_ucs(root: ET.Element) -> dict[str, str]:
    """FoleyForge stores UCS fields in the BWFXML/UCS and BWFXML/USER blocks."""
    fields = {tag.casefold(): name for name, tag in _ASWG_FIELDS.items()}
    values: dict[str, str] = {}
    for block_name in ("ucs", "user"):
        for block in root:
            if _local_name(block.tag).casefold() != block_name:
                continue
            for child in block:
                name = fields.get(_local_name(child.tag).casefold().replace("_", ""))
                value = (child.text or "").strip()
                if name and value:
                    values.setdefault(name, value)
    return values


def _keywords(root: ET.Element, raw: dict[str, str]) -> str:
    for block_name in ("aswg", "ucs", "user"):
        for block in root.iter():
            if _local_name(block.tag).casefold() != block_name:
                continue
            words = [(item.text or "").strip() for item in block
                     if _local_name(item.tag).casefold() in ("keyword", "keywords")]
            if any(words):
                return ", ".join(filter(None, words))
    return next((value for key, value in raw.items() if key.casefold() in ("txxx:keywords", "keywords")), "")


def read_aswg(path: str | Path) -> dict[str, str]:
    _root, values = _parse_ixml(_read_chunk(Path(path), b"iXML"))
    return {key: value for key, value in values.items() if value}


def _id3_tag_values(tags: ID3 | None) -> tuple[dict[str, str], dict[str, str], bool]:
    values: dict[str, str] = {}
    raw: dict[str, str] = {}
    if tags is None:
        return values, raw, False
    title = tags.getall("TIT2")
    artist = tags.getall("TPE1")
    if title and title[0].text:
        values["title"] = str(title[0].text[0])
    if artist and artist[0].text:
        values["artist"] = str(artist[0].text[0])
    comments = tags.getall("COMM")
    if comments and comments[0].text:
        values["description"] = str(comments[0].text[0])
    reverse = {description.casefold(): name for name, description in _TXXX_FIELDS.items()}
    for frame in tags.getall("TXXX"):
        text = str(frame.text[0]) if frame.text else ""
        raw[f"TXXX:{frame.desc}"] = text
        name = reverse.get(frame.desc.casefold())
        if name and text:
            values[name] = text
    return values, raw, bool(tags.getall("APIC"))


def _id3_values(path: Path) -> tuple[dict[str, str], dict[str, str], bool]:
    try:
        audio = MP3(path)
        return _id3_tag_values(audio.tags)
    except Exception:
        return {}, {}, False


@dataclass(frozen=True, slots=True)
class WaveInfo:
    frames: int
    samplerate: int
    channels: int
    subtype: str

    @property
    def duration(self) -> float:
        return self.frames / self.samplerate


def _wave_info(fmt: bytes, data_size: int) -> WaveInfo | None:
    """Only infer frame counts for unambiguous fixed-width PCM and float."""
    if len(fmt) < 16 or data_size <= 0:
        return None
    codec, channels, rate, byte_rate, align, bits = struct.unpack_from("<HHIIHH", fmt)
    if codec == 0xFFFE:
        # WAVEFORMATEXTENSIBLE with the standard PCM/IEEE float subtype GUID.
        if len(fmt) < 40 or fmt[28:] != bytes.fromhex("00001000800000aa00389b71"):
            return None
        extra, valid_bits = struct.unpack_from("<HH", fmt, 16)
        if extra < 22 or valid_bits != bits:
            return None
        codec = struct.unpack_from("<I", fmt, 24)[0]
    if codec == 1:
        subtype = {8: "PCM_U8", 16: "PCM_16", 24: "PCM_24", 32: "PCM_32"}.get(bits)
    elif codec == 3:
        subtype = {32: "FLOAT", 64: "DOUBLE"}.get(bits)
    else:
        return None
    if not subtype or not rate or not channels or align != channels * (bits // 8):
        return None
    if byte_rate != rate * align or data_size % align:
        return None
    return WaveInfo(data_size // align, rate, channels, subtype)


def read_wave_index(path: Path, file_size: int | None = None) -> tuple[AudioMetadata, WaveInfo | None]:
    """Collect tags and optional scan properties in the same RIFF/RF64 walk."""
    bext_body: bytes | None = None
    ixml_body: bytes | None = None
    id3_body: bytes | None = None
    fmt = b""
    info = None
    with path.open("rb") as stream:
        for chunk in _riff_chunks(stream):
            chunk_id = chunk.chunk_id.lower()
            if file_size is not None:
                end = chunk.data_offset + chunk.effective_size
                if end > file_size:
                    raise MetadataError("The WAVE file has a truncated chunk.")
                if chunk_id == b"fmt ":
                    fmt = stream.read(min(chunk.effective_size, 40))
                elif chunk_id == b"data":
                    info = _wave_info(fmt, chunk.effective_size)
                    # Avoid seeking to EOF on a spinning disk. Tags can also follow data.
                    if end + (chunk.effective_size & 1) >= file_size:
                        break
            if chunk_id not in (b"bext", b"ixml", b"id3 "):
                continue
            stream.seek(chunk.data_offset)
            body = stream.read(chunk.effective_size)
            if len(body) != chunk.effective_size:
                label = chunk.chunk_id.decode("ascii", "replace")
                raise MetadataError(f"The {label} chunk is truncated.")
            if chunk_id == b"bext" and bext_body is None:
                bext_body = body
            elif chunk_id == b"ixml" and ixml_body is None:
                ixml_body = body
            elif chunk_id == b"id3 " and id3_body is None:
                id3_body = body

    fallback: dict[str, str] = {}
    raw: dict[str, str] = {}
    has_artwork = False
    if id3_body:
        try:
            fallback, raw, has_artwork = _id3_tag_values(ID3(fileobj=io.BytesIO(id3_body)))
        except Exception:
            pass
    # Scans supply a size for the fast header walk. Keep the default path
    # strict for editing and verification: never rewrite a damaged chunk.
    issues = []
    try:
        root, aswg = _parse_ixml(ixml_body)
    except (MetadataError, LookupError, ValueError):
        if file_size is None:
            raise
        issues.append("ixml_invalid")
        root, aswg = _parse_ixml(None)
    words = aswg.get("keywords", _keywords(root, raw))
    if words or "keywords" in aswg:
        raw["Keywords"] = words
        fallback["keywords"] = words
    for name, value in aswg.items():
        if value or name not in fallback:
            fallback[name] = value
    for name, value in _vendor_ucs(root).items():
        fallback.setdefault(name, value)
    try:
        fallback["description"] = _parse_bext_description(bext_body)
    except MetadataError:
        if file_size is None:
            raise
        if bext_body is not None and len(bext_body) >= 256:
            issues.append("bext_non_ascii")
            raw_description = bext_body[:256].split(b"\0", 1)[0]
            fallback["description"] = raw_description.decode("utf-8", errors="replace").rstrip()
        else:
            issues.append("bext_short")
    return AudioMetadata(path=str(path), raw=raw, has_artwork=has_artwork, index_issues=tuple(issues), **fallback), info


def read_audio_metadata(path: str | Path) -> AudioMetadata:
    source = Path(path)
    extension = source.suffix.casefold()
    values: dict[str, str] = {}
    raw: dict[str, str] = {}
    has_artwork = False
    if extension == ".wav":
        return read_wave_index(source)[0]
    elif extension == ".mp3":
        values, raw, has_artwork = _id3_values(source)
    elif extension == ".flac":
        audio = FLAC(source)
        mapping = {
            "title": "TITLE",
            "artist": "ARTIST",
            "description": "DESCRIPTION",
            "category": "FXCATEGORY",
            "sub_category": "FXSUBCATEGORY",
            "cat_id": "FXCATEGORYID",
            "library": "SOUNDEFFECTSLIBRARY",
            "keywords": "KEYWORDS",
        }
        for name, tag in mapping.items():
            item = audio.get(tag, [])
            if item:
                values[name] = str(item[0])
        tag_items = getattr(audio.tags, "items", lambda: ())
        raw = {str(key): "; ".join(map(str, value)) for key, value in tag_items()}
        has_artwork = bool(audio.pictures)
    return AudioMetadata(path=str(source), raw=raw, has_artwork=has_artwork, index_issues=(), **values)


def _description_body(existing: bytes | None, description: str) -> bytes:
    try:
        encoded = description.encode("ascii")
    except UnicodeEncodeError as error:
        raise MetadataError("BWF Description only supports ASCII characters.") from error
    if len(encoded) > 256:
        raise MetadataError("BWF Description exceeds the 256-byte limit.")
    body = bytearray(existing if existing is not None else bytes(602))
    if len(body) < 602:
        body.extend(bytes(602 - len(body)))
    body[:256] = encoded.ljust(256, b"\0")
    return bytes(body)


def _ixml_body(existing: bytes | None, patch: MetadataPatch) -> bytes:
    ET.register_namespace("aswg", ASWG_NAMESPACE)
    root, _values = _parse_ixml(existing)
    aswg: ET.Element | None = None
    for element in root.iter():
        if _local_name(element.tag).casefold() == "aswg" and element.tag.startswith(f"{{{ASWG_NAMESPACE}}}"):
            aswg = element
            break
    if aswg is None:
        aswg = ET.SubElement(root, f"{{{ASWG_NAMESPACE}}}ASWG")
    aswg.set("schemaVersion", ASWG_SCHEMA_VERSION)
    requested = patch.requested()
    for field_name, xml_name in _ASWG_FIELDS.items():
        if field_name not in requested:
            continue
        child = next((item for item in aswg if _local_name(item.tag) == xml_name), None)
        if child is None:
            child = ET.SubElement(aswg, f"{{{ASWG_NAMESPACE}}}{xml_name}")
        child.text = requested[field_name]
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _copy_exact(
    source: BinaryIO, destination: BinaryIO, count: int, digest: hashlib._Hash | None = None,
    *, cancelled: Callable[[], bool] | None = None,
) -> None:
    remaining = count
    while remaining:
        if cancelled and cancelled():
            raise InterruptedError("Transfer cancelled")
        block = source.read(min(remaining, _BUFFER_SIZE))
        if not block:
            raise MetadataError("The source WAVE file ended inside a chunk.")
        destination.write(block)
        if digest is not None:
            digest.update(block)
        remaining -= len(block)


def _write_chunk(destination: BinaryIO, chunk_id: bytes, body: bytes) -> None:
    destination.write(struct.pack("<4sI", chunk_id, len(body)))
    destination.write(body)
    if len(body) & 1:
        destination.write(b"\0")


def wave_data_sha256(path: str | Path, *, cancelled: Callable[[], bool] | None = None) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in _riff_chunks(stream):
            if chunk.chunk_id == b"data":
                stream.seek(chunk.data_offset)
                remaining = chunk.effective_size
                while remaining:
                    if cancelled and cancelled():
                        raise InterruptedError("Transfer cancelled")
                    block = stream.read(min(remaining, _BUFFER_SIZE))
                    if not block:
                        raise MetadataError("The WAVE data chunk is truncated.")
                    digest.update(block)
                    remaining -= len(block)
                return digest.hexdigest()
    raise MetadataError("The WAVE file does not contain a data chunk.")


def _rewrite_wave(source_path: Path, destination_path: Path, patch: MetadataPatch) -> None:
    wants_bext = patch.description is not None
    wants_ixml = any(getattr(patch, name) is not None for name in _ASWG_FIELDS)
    existing_bext = _read_chunk(source_path, b"bext") if wants_bext else None
    existing_ixml = _read_chunk(source_path, b"iXML") if wants_ixml else None
    bext_body = _description_body(existing_bext, patch.description or "") if wants_bext else None
    ixml_body = _ixml_body(existing_ixml, patch) if wants_ixml else None
    seen_bext = False
    seen_ixml = False
    ds64_body_offset: int | None = None

    with source_path.open("rb") as source, destination_path.open("w+b") as destination:
        header = source.read(12)
        if len(header) != 12 or header[:4] not in (b"RIFF", b"RF64", b"BW64") or header[8:] != b"WAVE":
            raise MetadataError("The file is not a supported RIFF/RF64 WAVE file.")
        form = header[:4]
        destination.write(form + (b"\xff\xff\xff\xff" if form != b"RIFF" else b"\0\0\0\0") + b"WAVE")
        source.seek(0)
        chunks = list(_riff_chunks(source))
        for chunk in chunks:
            source.seek(chunk.data_offset)
            if chunk.chunk_id == b"data":
                if bext_body is not None and not seen_bext:
                    _write_chunk(destination, b"bext", bext_body)
                    seen_bext = True
                if ixml_body is not None and not seen_ixml:
                    _write_chunk(destination, b"iXML", ixml_body)
                    seen_ixml = True
            if chunk.chunk_id == b"bext" and bext_body is not None:
                if not seen_bext:
                    _write_chunk(destination, b"bext", bext_body)
                seen_bext = True
            elif chunk.chunk_id == b"iXML" and ixml_body is not None:
                if not seen_ixml:
                    _write_chunk(destination, b"iXML", ixml_body)
                seen_ixml = True
            else:
                destination.write(struct.pack("<4sI", chunk.chunk_id, chunk.declared_size))
                if chunk.chunk_id == b"ds64":
                    ds64_body_offset = destination.tell()
                _copy_exact(source, destination, chunk.effective_size)
                if chunk.effective_size & 1:
                    padding = source.read(1)
                    destination.write(padding if padding else b"\0")
        if bext_body is not None and not seen_bext:
            _write_chunk(destination, b"bext", bext_body)
        if ixml_body is not None and not seen_ixml:
            _write_chunk(destination, b"iXML", ixml_body)

        total_size = destination.tell()
        if form == b"RIFF":
            if total_size - 8 > 0xFFFFFFFF:
                raise MetadataError("Metadata growth would exceed the RIFF size limit.")
            destination.seek(4)
            destination.write(struct.pack("<I", total_size - 8))
        elif ds64_body_offset is not None:
            destination.seek(ds64_body_offset)
            destination.write(struct.pack("<Q", total_size - 8))


def _set_id3(path: Path, patch: MetadataPatch, wave: bool) -> None:
    audio = WAVE(path) if wave else MP3(path)
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    if not isinstance(tags, ID3):
        raise MetadataError("The file does not expose writable ID3 tags.")
    if patch.title is not None:
        tags.setall("TIT2", [TIT2(encoding=3, text=[patch.title])])
    if patch.artist is not None:
        tags.setall("TPE1", [TPE1(encoding=3, text=[patch.artist])])
    if not wave and patch.description is not None:
        tags.setall("COMM", [COMM(encoding=3, lang="eng", desc="Description", text=[patch.description])])
    for field_name, description in _TXXX_FIELDS.items():
        value = getattr(patch, field_name)
        if value is not None:
            tags.delall(f"TXXX:{description}")
            tags.add(TXXX(encoding=3, desc=description, text=[value]))
    audio.save()


def _set_vorbis(path: Path, patch: MetadataPatch) -> None:
    audio = FLAC(path)
    mapping = {
        "title": "TITLE",
        "artist": "ARTIST",
        "description": "DESCRIPTION",
        "category": "FXCATEGORY",
        "sub_category": "FXSUBCATEGORY",
        "cat_id": "FXCATEGORYID",
        "library": "SOUNDEFFECTSLIBRARY",
        "keywords": "KEYWORDS",
    }
    for field_name, tag in mapping.items():
        value = getattr(patch, field_name)
        if value is not None:
            audio[tag] = [value]
    audio.save()


def _verify(metadata: AudioMetadata, patch: MetadataPatch) -> None:
    for field_name, expected in patch.requested().items():
        actual = getattr(metadata, field_name)
        if actual != expected:
            raise MetadataError(f"Verification failed for {field_name}: expected {expected!r}, got {actual!r}.")


def write_metadata(
    path: str | Path, patch: MetadataPatch, *, expected_stat: os.stat_result | None = None,
) -> MetadataWriteResult:
    source = Path(path)
    requested = patch.requested()
    if not requested:
        return MetadataWriteResult(str(source), False, error_code="empty_patch", error_message="No metadata fields were requested.")
    if not source.is_file():
        return MetadataWriteResult(str(source), False, error_code="missing_file", error_message="The source file does not exist.")
    extension = source.suffix.casefold()
    if extension not in {".wav", ".mp3", ".flac"}:
        return MetadataWriteResult(str(source), False, error_code="unsupported_format", error_message="Only WAV, MP3, and FLAC are writable.")

    token = uuid.uuid4().hex
    temporary = source.with_name(f".{source.stem}.{token}.tmp{source.suffix}")
    backup = source.with_name(f".{source.name}.{token}.backup")
    original_data_hash: str | None = None
    linked = False
    replaced = False
    try:
        original = source.stat()
        if expected_stat is not None and not same_file_version(expected_stat, original):
            raise MetadataError("Source changed before metadata writing. Preview again.")
        if extension == ".wav":
            original_data_hash = wave_data_sha256(source)
            _rewrite_wave(source, temporary, patch)
            if patch.title is not None or patch.artist is not None or any(getattr(patch, name) is not None for name in _TXXX_FIELDS):
                _set_id3(temporary, patch, wave=True)
            if wave_data_sha256(temporary) != original_data_hash:
                raise MetadataError("The audio data chunk changed during metadata writing.")
        else:
            shutil.copy2(source, temporary)
            if extension == ".mp3":
                _set_id3(temporary, patch, wave=False)
            else:
                _set_vorbis(temporary, patch)

        staged_metadata = read_audio_metadata(temporary)
        _verify(staged_metadata, patch)
        shutil.copystat(source, temporary)
        staged = temporary.stat()
        if not same_file_version(original, source.stat()):
            raise MetadataError("Source changed during metadata writing. Preview again.")
        os.link(source, backup)
        linked = True
        if not same_file_version(original, backup.stat()):
            raise MetadataError("Source changed before publication. Preview again.")
        os.replace(temporary, source)
        replaced = True
        final_metadata = read_audio_metadata(source)
        _verify(final_metadata, patch)
        if original_data_hash is not None and wave_data_sha256(source) != original_data_hash:
            raise MetadataError("The final audio data chunk does not match the source.")
        final_stat = source.stat()
        if not same_file_version(staged, final_stat):
            raise MetadataError("Source changed during metadata verification.")
    except Exception as error:
        if linked:
            try:
                if replaced:
                    if not same_file_version(staged, source.stat()):
                        raise MetadataError("The destination changed. Refusing to overwrite it.")
                    os.replace(backup, source)
                elif os.path.samestat(source.stat(), backup.stat()):
                    backup.unlink()
                else:
                    raise MetadataError("The destination changed before replacement.")
            except (OSError, MetadataError) as recovery_error:
                return MetadataWriteResult(
                    str(source), False, error_code="recovery_failed",
                    error_message=f"{error} Recovery failed: {recovery_error}. Check the original backup at {backup}",
                )
        code = "metadata_error" if isinstance(error, MetadataError) else type(error).__name__.casefold()
        return MetadataWriteResult(str(source), False, error_code=code, error_message=str(error))
    finally:
        if not replaced:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    # A verified write must not be rolled back because cleanup was blocked.
    warning = ""
    try:
        backup.unlink(missing_ok=True)
    except OSError as error:
        warning = f"File verified. Could not remove the backup at {backup}: {error}"
    return MetadataWriteResult(str(source), True, tuple(requested), final_metadata, source_stat=final_stat, warning=warning)


def copy_wave_metadata_for_region(
    source: str | Path, destination: str | Path, start_frame: int,
    *, cancelled: Callable[[], bool] | None = None, rate_ratio: float = 1,
) -> None:
    """Copy compatible BWF/iXML chunks to a newly exported WAVE file."""

    source_path = Path(source)
    destination_path = Path(destination)
    bext: bytes | None = _read_chunk(source_path, b"bext")
    ixml = _read_chunk(source_path, b"iXML")
    if bext is None and ixml is None:
        return
    if bext is not None:
        mutable_bext = bytearray(bext)
        if len(mutable_bext) >= 346:
            reference = struct.unpack_from("<Q", mutable_bext, 338)[0]
            stamp = reference + max(0, start_frame)
            struct.pack_into("<Q", mutable_bext, 338, stamp if rate_ratio == 1 else round(stamp * rate_ratio))
        bext = bytes(mutable_bext)

    replacements = {chunk_id: body for chunk_id, body in ((b"bext", bext), (b"iXML", ixml)) if body is not None}
    temporary = destination_path.with_name(f".{destination_path.stem}.{uuid.uuid4().hex}.metadata.wav")
    # Hash the original data chunk while copying it. Reading it separately can
    # add hundreds of megabytes of unnecessary I/O to a surround region.
    original = hashlib.sha256()
    seen: set[bytes] = set()
    try:
        with destination_path.open("rb") as source_stream, temporary.open("w+b") as destination_stream:
            header = source_stream.read(12)
            if len(header) != 12 or header[:4] != b"RIFF" or header[8:] != b"WAVE":
                raise MetadataError("The region export is not a RIFF WAVE file.")
            destination_stream.write(b"RIFF\0\0\0\0WAVE")
            source_stream.seek(0)
            for chunk in _riff_chunks(source_stream):
                source_stream.seek(chunk.data_offset)
                if chunk.chunk_id == b"data":
                    for chunk_id, body in replacements.items():
                        if chunk_id not in seen:
                            _write_chunk(destination_stream, chunk_id, body)
                            seen.add(chunk_id)
                if chunk.chunk_id in replacements:
                    _write_chunk(destination_stream, chunk.chunk_id, replacements[chunk.chunk_id])
                    seen.add(chunk.chunk_id)
                else:
                    destination_stream.write(struct.pack("<4sI", chunk.chunk_id, chunk.declared_size))
                    digest = original if chunk.chunk_id == b"data" and b"data" not in seen else None
                    _copy_exact(source_stream, destination_stream, chunk.effective_size, digest, cancelled=cancelled)
                    if digest is not None:
                        seen.add(b"data")
                    if chunk.effective_size & 1:
                        destination_stream.write(source_stream.read(1) or b"\0")
            total_size = destination_stream.tell()
            destination_stream.seek(4)
            destination_stream.write(struct.pack("<I", total_size - 8))
        if wave_data_sha256(temporary, cancelled=cancelled) != original.hexdigest():
            raise MetadataError("Region metadata copying changed the exported audio samples.")
        os.replace(temporary, destination_path)
    finally:
        temporary.unlink(missing_ok=True)
