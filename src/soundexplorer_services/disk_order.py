"""Bounded, advisory ordering of local reads on Windows seek devices."""

import os
import struct
from collections import deque

if os.name == "nt":
    import _winapi
    import ctypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)

# Limit both the sorting window and optional handoff to the subsequent analysis.
SEEK_WINDOW = 16_384
FIRST_READS = 32
_MIN_WINDOW = 256
_MAX_HINTS = 262_144

_IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
_FSCTL_GET_RETRIEVAL_POINTERS = 0x00090073
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000


def _query(path, code, request, size):
    # Zero desired access, share read/write/delete. Never follow a file
    # reparse point to fetch its data, and close before the actual reader.
    handle = _winapi.CreateFile(path, 0, 7, 0, 3, _FILE_FLAG_OPEN_REPARSE_POINT, 0)
    try:
        output = ctypes.create_string_buffer(size)
        used = ctypes.c_uint32()
        ok = _kernel.DeviceIoControl(
            ctypes.c_void_p(handle), code, request, len(request), output, size, ctypes.byref(used), None
        )
        # ERROR_MORE_DATA is expected for fragmented files. The first
        # complete extent is sufficient, so never request the remaining map.
        if not ok and (code != _FSCTL_GET_RETRIEVAL_POINTERS or ctypes.get_last_error() != 234):
            return b""
        return output.raw[:used.value]
    finally:
        _winapi.CloseHandle(handle)


def incurs_seek_penalty(drive):
    if os.name != "nt" or len(drive) != 2 or drive[1] != ":" or not drive[0].isascii() or not drive[0].isalpha():
        return False
    try:
        if _kernel.GetDriveTypeW(drive + "\\") != 3:  # DRIVE_FIXED
            return False
        # StorageDeviceSeekPenaltyProperty, PropertyStandardQuery.
        data = _query("\\\\.\\" + drive, _IOCTL_STORAGE_QUERY_PROPERTY, struct.pack("<III", 7, 0, 0), 12)
        return len(data) >= 9 and data[8] == 1
    except OSError:
        return False


def first_cluster(path):
    """Logical cluster of the first extent, or None if unavailable."""
    if os.name != "nt":
        return None
    try:
        data = _query(path, _FSCTL_GET_RETRIEVAL_POINTERS, bytes(8), 32)
    except (OSError, ValueError):
        return None
    if len(data) == 32:
        count, start, end, lcn = struct.unpack("<I4xqqq", data)
        if count and start == 0 and end > 0 and lcn >= 0:
            return lcn
    return None


class DiskOrder:
    """One drive, one scan and its follow-up analysis. Hints never identify jobs."""

    def __init__(self, drive):
        self.drive = drive
        self._hints = {}
        self.windows = 0
        self.probes = 0
        self.reused = 0
        self._slow_reads = deque(maxlen=FIRST_READS)

    def record_read(self, elapsed):
        if elapsed > 0:
            self._slow_reads.append(elapsed >= 0.002)

    @property
    def needs_sweep(self):
        # A scan may already have warmed the whole clip. Preserve SQLite
        # locality until at least a quarter of recent reads cost 2 ms each.
        return len(self._slow_reads) >= 8 and sum(self._slow_reads) * 4 >= len(self._slow_reads)

    def arrange(self, entries, path_of, interrupted, *, remember=False):
        if len(entries) < _MIN_WINDOW:
            return entries

        def position(entry):
            path = path_of(entry)
            # A collision can only change order. Job ownership and results
            # always use the original path, size and timestamp.
            key = hash(path)
            cached = self._hints.get(key)
            if cached is not None:
                self.reused += 1
                return cached
            self.probes += 1
            lcn = first_cluster(path)
            if remember and lcn is not None and len(self._hints) < _MAX_HINTS:
                self._hints[key] = lcn
            return lcn

        # Avoid a full metadata pass on already ordered or unsupported volumes.
        sample = {}
        for i in range(0, len(entries), max(1, len(entries) // 32)):
            if interrupted():
                return entries
            sample[i] = position(entries[i])
        known = [value for value in sample.values() if value is not None]
        if not known or known == sorted(known):
            return entries
        positions = []
        for i, entry in enumerate(entries):
            if interrupted():
                return entries
            positions.append(sample[i] if i in sample else position(entry))
        self.windows += 1
        order = sorted(range(len(entries)), key=lambda i: (positions[i] is None, positions[i]))
        return [entries[i] for i in order]
