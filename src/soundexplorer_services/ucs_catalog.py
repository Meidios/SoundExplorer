"""Public UCS distribution. Only the bilingual category columns are kept locally."""

import csv
import io
import logging
import re
import struct
import urllib.parse
import urllib.request
import zlib
from datetime import date
from pathlib import Path

from PySide6.QtCore import QLockFile

from soundexplorer_core.safety import error_code, read_object, write_object

HOME = "https://universalcategorysystem.com/"
RESOURCES = "https://resources.universalcategorysystem.com/"
BUNDLED_VERSION = "8.2.1"
BUNDLED = Path(__file__).with_name("ucs_categories.csv")
FIELDS = ("Category", "SubCategory", "CatID", "Category_zh", "SubCategory_zh")
CATALOG_NAME = "ucs_official.json"


def parse_catalog(text):
    records = []
    codes = set()
    pairs = set()
    for row in csv.DictReader(io.StringIO(text), strict=True):
        fields = tuple((row[key] or "").strip() for key in FIELDS)
        category, sub, code, _, _ = fields
        if not all(fields) or max(map(len, fields)) > 160 or not re.fullmatch(r"[A-Za-z0-9]+", code):
            raise ValueError("Invalid UCS row")
        pair = category.casefold(), sub.casefold()
        if code.casefold() in codes or pair in pairs:
            raise ValueError("Duplicate UCS row")
        codes.add(code.casefold())
        pairs.add(pair)
        records.append(fields)
    if len(records) < 753 or len({row[0] for row in records}) < 82:
        raise ValueError("Incomplete UCS release")
    return records


def version_number(version):
    if not isinstance(version, str) or not re.fullmatch(r"\d+(?:\.\d+){1,3}", version):
        raise ValueError("Invalid UCS version")
    return tuple(map(int, version.split(".")))


def read_catalog(directory):
    try:
        state = read_object(directory / CATALOG_NAME)
        if version_number(state["version"]) > version_number(BUNDLED_VERSION):
            return state["version"], parse_catalog(state["csv"])
    except (OSError, ValueError, KeyError, TypeError, csv.Error, RecursionError):
        pass
    return BUNDLED_VERSION, parse_catalog(BUNDLED.read_text(encoding="utf-8"))


def official_version():
    with urllib.request.urlopen(HOME, timeout=8) as page:
        html = page.read(1024 * 1024).decode("utf-8")
    versions = re.findall(r"\b(?:Version|UCS)\s+v?(\d+(?:\.\d+){1,3})\b", html, re.I)
    return max(versions, key=version_number)


def extract_table(stream):
    # Dropbox streams a stored ZIP with a trailing data descriptor for each file.
    # Stop at the Soundminer table rather than fetching hundreds of MB of unrelated apps.
    data = bytearray()
    marker = b"Soundminer/_categorylist.csv"
    offset = None
    while len(data) < 32 * 1024 * 1024:
        chunk = stream.read(128 * 1024)
        if not chunk:
            break
        data.extend(chunk)
        if offset is None:
            name = data.find(marker, max(0, len(data) - len(chunk) - len(marker)))
            if name < 30 or data[name - 30:name - 26] != b"PK\x03\x04":
                continue
            flags, method = struct.unpack_from("<HH", data, name - 24)
            length, extra = struct.unpack_from("<HH", data, name - 4)
            if length != len(marker) or method != 0 or not flags & 8:
                raise ValueError("Unexpected UCS archive format")
            offset = name + length + extra
        end = data.find(b"PK\x07\x08", offset)
        if end >= 0 and end + 16 <= len(data):
            payload = data[offset:end]
            crc, packed, size = struct.unpack_from("<III", data, end + 4)
            if packed != size or size != len(payload) or crc != zlib.crc32(payload):
                raise ValueError("Damaged UCS table")
            return payload.decode("utf-8-sig")
    raise ValueError("UCS table unavailable")


def download_catalog():
    with urllib.request.urlopen(RESOURCES, timeout=15) as response:
        target = urllib.parse.urlsplit(response.geturl())
        if target.scheme != "https" or target.hostname not in ("www.dropbox.com", "dropbox.com"):
            raise ValueError("Unexpected UCS resource location")
        query = urllib.parse.parse_qs(target.query)
        query["dl"] = ["1"]
        link = target._replace(query=urllib.parse.urlencode(query, doseq=True)).geturl()
    with urllib.request.urlopen(link, timeout=35) as stream:
        rows = parse_catalog(extract_table(stream))
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(FIELDS)
    writer.writerows(rows)
    return output.getvalue()


def check_catalog(directory):
    """Run off the GUI thread. Serialize daily checks across application instances."""
    lock = QLockFile(str(directory / "ucs_check.lock"))
    if not lock.tryLock(0):
        return
    try:
        today = date.today().isoformat()
        stamp = directory / "ucs_check.json"
        try:
            if read_object(stamp).get("date") == today:
                return
        except (OSError, ValueError, RecursionError):
            pass
        version, _ = read_catalog(directory)
        latest = official_version()
        if version_number(latest) > version_number(version):
            content = download_catalog()
            write_object(directory / CATALOG_NAME, {"version": latest, "csv": content})
        write_object(stamp, {"date": today})
    except Exception as exc:
        logging.info("UCS update unavailable (%s)", error_code(exc))
    finally:
        lock.unlock()
