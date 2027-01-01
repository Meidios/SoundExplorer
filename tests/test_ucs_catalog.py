"""Exercise the official stream format and atomic cache without a network connection."""

import io
import struct
import zlib
from unittest.mock import MagicMock

import pytest

from soundexplorer_core.safety import write_object
from soundexplorer_services import ucs_catalog as catalog
from soundexplorer_ui.ucs import UCSManager


def test_catalog_stream_stops_at_verified_table():
    name = b"Soundminer/_categorylist.csv"
    data = catalog.BUNDLED.read_bytes()
    header = struct.pack("<4s5H3I2H", b"PK\x03\x04", 20, 8, 0, 0, 0, 0, 0, 0, len(name), 0)
    end = struct.pack("<4sIII", b"PK\x07\x08", zlib.crc32(data), len(data), len(data))
    prefix = bytes(131032) + header + name
    stream = io.BytesIO(prefix + data + end + bytes(256 * 1024))
    assert catalog.extract_table(stream) == data.decode()
    assert stream.tell() < len(stream.getbuffer())
    with pytest.raises(ValueError):
        catalog.extract_table(io.BytesIO(prefix + data + end[:-1]))
    with pytest.raises(ValueError):
        catalog.extract_table(io.BytesIO(prefix + data.lower() + end))


def test_daily_catalog_offline_fallback_and_custom_imports(tmp_path, monkeypatch):
    custom = {"CUSTOM": [["Sound", "CustomId"]]}
    write_object(tmp_path / "ucs_data.json", custom)
    version = MagicMock(return_value="8.3")
    monkeypatch.setattr(catalog, "official_version", version)
    new = catalog.BUNDLED.read_text(encoding="utf-8") + "NEW,ADDED,NewAdded,新增,分类\n"
    monkeypatch.setattr(catalog, "download_catalog", lambda: new)
    catalog.check_catalog(tmp_path)
    catalog.check_catalog(tmp_path)
    version.assert_called_once()
    manager = UCSManager(tmp_path)
    assert manager.label("NEW", "ADDED") == "ADDED  分类"
    assert manager.subcategories("CUSTOM") == [("Sound", "CustomId")]
    write_object(tmp_path / "ucs_check.json", {"date": "2000-01-01"})
    version.side_effect = OSError("offline")
    catalog.check_catalog(tmp_path)
    assert catalog.read_catalog(tmp_path)[0] == "8.3"
    write_object(tmp_path / catalog.CATALOG_NAME, {"version": "8.4", "csv": new[:500]})
    assert catalog.read_catalog(tmp_path)[0] == catalog.BUNDLED_VERSION
