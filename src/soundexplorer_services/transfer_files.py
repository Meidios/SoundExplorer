"""Publish complete drag files without replacing another application's output."""

import os
from itertools import count

from soundexplorer_core.source_identity import same_file_version


class TransferChangedError(OSError):
    """An existing export no longer belongs to this drag operation."""


def publish_new(temporary, requested, cancelled):
    # Take the identity from the private file. A path lookup after publication
    # could already point at another application's replacement.
    version = temporary.stat()
    for number in count():
        if cancelled():
            raise InterruptedError("Transfer cancelled")
        target = requested if not number else requested.with_stem(f"{requested.stem}_{number}")
        try:
            if os.name == "nt":
                os.rename(temporary, target)  # MoveFile without REPLACE_EXISTING
            else:
                # POSIX rename replaces existing files. Create the public name exclusively.
                os.link(temporary, target)
        except FileExistsError:
            continue
        if os.name != "nt":
            temporary.unlink()
        return target, version


def _check_version(expected, current):
    if not expected.st_ino or not same_file_version(expected, current):
        raise TransferChangedError("Transfer file changed. The current file was kept.")


def discard_transfer(path, version):
    try:
        if os.name == "nt":
            _discard_windows(path, version)
        else:
            _check_version(version, path.lstat())
            path.unlink()
    except FileNotFoundError:
        pass  # The receiver already moved the file.


def _discard_windows(path, version):
    """Check and delete through one handle. Never reopen a checked name for deletion."""
    import _winapi
    import ctypes
    import msvcrt

    # Deny concurrent writes and renames for this short operation only. Opening
    # the reparse point itself prevents a replacement link from redirecting us.
    delete_access, read_attributes = 0x10000, 0x80
    share_read, open_reparse_point = 1, 0x00200000
    handle = _winapi.CreateFile(
        str(path), delete_access | read_attributes, share_read, 0, _winapi.OPEN_EXISTING, open_reparse_point, 0
    )
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        _winapi.CloseHandle(handle)
        raise
    try:
        _check_version(version, os.fstat(fd))
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        disposition = ctypes.c_ubyte(1)  # FILE_DISPOSITION_INFO.DeleteFile
        if not kernel.SetFileInformationByHandle(
            ctypes.c_void_p(handle), 4, ctypes.byref(disposition), ctypes.sizeof(disposition)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        os.close(fd)  # The descriptor took ownership of the native handle.
