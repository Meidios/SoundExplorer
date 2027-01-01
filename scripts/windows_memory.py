"""Process-local Windows memory counters for isolated benchmarks."""

from ctypes import POINTER, Structure, byref, c_size_t, c_uint64, c_void_p, create_unicode_buffer, sizeof, windll
from ctypes.wintypes import DWORD, HANDLE, LPWSTR
from pathlib import Path


class _Counters(Structure):
    _fields_ = [
        ("size", DWORD),
        ("faults", DWORD),
        ("peak", c_size_t),
        ("working", c_size_t),
        ("quota_and_pagefile", c_size_t * 6),
        ("private", c_size_t),
    ]


class _Region(Structure):
    _fields_ = [
        ("base", c_void_p),
        ("allocation", c_void_p),
        ("protection", DWORD),
        ("size", c_size_t),
        ("state", DWORD),
        ("access", DWORD),
        ("type", DWORD),
    ]


_kernel = windll.kernel32
_kernel.GetCurrentProcess.restype = HANDLE
_kernel.GetCurrentThread.restype = HANDLE
_kernel.QueryThreadCycleTime.argtypes = [HANDLE, POINTER(c_uint64)]
_process = _kernel.GetCurrentProcess()
_query = _kernel.VirtualQuery
_query.argtypes = [c_void_p, POINTER(_Region), c_size_t]
_query.restype = c_size_t
_name = windll.psapi.GetMappedFileNameW
_name.argtypes = [HANDLE, c_void_p, LPWSTR, DWORD]
_counters = windll.psapi.GetProcessMemoryInfo
_counters.argtypes = [HANDLE, POINTER(_Counters), DWORD]


def thread_cycles():
    """Read the calling thread's CPU cycles. Clock rates can vary between samples."""
    cycles = c_uint64()
    if not _kernel.QueryThreadCycleTime(_kernel.GetCurrentThread(), byref(cycles)):
        raise OSError("QueryThreadCycleTime failed")
    return cycles.value


def process_memory():
    """Read the current process counters without traversing memory mappings."""
    counters = _Counters()
    counters.size = sizeof(counters)
    if not _counters(_process, byref(counters), counters.size):
        raise OSError("GetProcessMemoryInfo failed")
    return counters


def memory_mib(path):
    """Working set, private commit and mapped address space are overlapping measures."""
    suffix = str(Path(path).absolute()).split(":", 1)[-1].casefold()
    region = _Region()
    buffer = create_unicode_buffer(32768)
    address = mapped = 0
    while _query(address, byref(region), sizeof(region)):
        if region.type == 0x40000 and region.state == 0x1000:  # MEM_MAPPED, MEM_COMMIT
            if _name(_process, region.base, buffer, len(buffer)) and buffer.value.casefold().endswith(suffix):
                mapped += region.size
        address = (region.base or 0) + region.size
    counters = process_memory()
    handles = DWORD()
    if not _kernel.GetProcessHandleCount(HANDLE(_process), byref(handles)):
        raise OSError("GetProcessHandleCount failed")
    return [round(v / 1048576, 1) for v in (counters.working, counters.private, mapped, counters.peak)] + [
        handles.value
    ]
