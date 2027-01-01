"""Identify the media disks a library job must reserve, away from the GUI."""

import logging
import os
import sqlite3
import struct
from concurrent.futures import CancelledError
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QThread

from soundexplorer_core.storage import is_network_path
from soundexplorer_services.analysis_io import AnalysisReads
from soundexplorer_services.disk_order import _query

if os.name == "nt":
    import ctypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)

_IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000


@dataclass(frozen=True)
class LibraryJob:
    path: str
    # None means analysis. An empty tuple is a UCS-only scan.
    roots: tuple[str, ...] | None = None
    recovery: bool = False


def _disk_numbers(data):
    # VOLUME_DISK_EXTENTS has an aligned 8-byte header and 24-byte DISK_EXTENTs.
    if len(data) < 8:
        return frozenset()
    count = struct.unpack_from("<I", data)[0]
    if len(data) < 8 + count * 24:
        return frozenset()
    return frozenset(struct.unpack_from("<I", data, 8 + i * 24)[0] for i in range(count))


def source_disks(path, volumes):
    """An empty set means unknown and requires exclusive access."""
    if is_network_path(path):
        # SMB doesn't expose the server's physical disks. Include mapped shares.
        return frozenset({"network"})
    if os.name != "nt":
        return frozenset()
    mount = ctypes.create_unicode_buffer(32768)
    if not _kernel.GetVolumePathNameW(os.path.abspath(path), mount, len(mount)):
        return frozenset()
    if mount.value not in volumes:
        name = ctypes.create_unicode_buffer(128)
        if not _kernel.GetVolumeNameForVolumeMountPointW(mount, name, len(name)):
            return frozenset()
        data = _query(name.value.rstrip("\\"), _IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, b"", 8 + 256 * 24)
        volumes[mount.value] = _disk_numbers(data)
    return volumes[mount.value]


def _library_sources(db):
    # Include mount points and junctions added as roots. Seek through the path
    # index one drive at a time for loose files and legacy indexes without roots.
    for (path,) in db.execute("SELECT path FROM scan_roots"):
        yield path
    start = ""
    while row := db.execute("SELECT path FROM files WHERE path>=? ORDER BY path LIMIT 1", (start,)).fetchone():
        path = row[0]
        yield path
        drive = os.path.splitdrive(path)[0]
        if not drive or not path.startswith(drive):
            yield ""
            return
        start = drive[:-1] + chr(ord(drive[-1]) + 1)


def job_disks(job, reads):
    sources = list(job.roots or ())
    if job.roots is None or job.recovery:
        with closing(sqlite3.connect(Path(job.path).as_uri() + "?mode=ro", uri=True)) as db:
            sources.extend(_library_sources(db))
    disks, volumes = set(), {}
    for path in dict.fromkeys(sources):
        if not path:
            return frozenset()
        found = reads.call(source_disks, path, volumes)
        if not found:
            return frozenset()
        disks.update(found)
    return frozenset(disks)


def conflicts(left, right):
    return not left or not right or not left.isdisjoint(right)


class DiskProbe(QThread):
    """Only needed when two requests overlap. Never open the audio data."""

    def __init__(self, request, parent):
        super().__init__(parent)
        self.request = request
        self.disks = frozenset()
        self.reads = AnalysisReads()
        self.cancelled = False

    def run(self):
        try:
            self.disks = job_disks(self.request, self.reads)
        except CancelledError:
            pass
        except Exception as error:
            logging.getLogger("soundexplorer.scan").warning("Exclusive disk fallback (%s)", type(error).__name__)

    def cancel(self):
        self.cancelled = True
        self.reads.stop()
