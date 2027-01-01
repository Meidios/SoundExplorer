"""Manage only SoundExplorer's entry in a REAPER resource folder."""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import sys
from pathlib import Path

from soundexplorer_core.safety import temporary_sibling

BRIDGE = "SoundExplorer_Bridge.lua"
BEGIN = b"-- BEGIN SoundExplorer Bridge"
END = b"-- END SoundExplorer Bridge"


class BridgeInstallError(Exception):
    """Safe to display without exposing startup script contents."""


def _running_portable() -> Path | None:
    """A portable REAPER stores reaper.ini beside the running executable."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes as w

    user = ctypes.WinDLL("user32")
    kernel = ctypes.WinDLL("kernel32")
    user.FindWindowW.argtypes = [w.LPCWSTR, w.LPCWSTR]
    user.FindWindowW.restype = w.HWND
    user.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    window = user.FindWindowW("REAPERwnd", None)
    pid = w.DWORD()
    if not window or not user.GetWindowThreadProcessId(window, ctypes.byref(pid)):
        return None
    process = kernel.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        path = ctypes.create_unicode_buffer(32768)
        size = w.DWORD(len(path))
        if kernel.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size)):
            exe = Path(path.value)
            if exe.name.lower() == "reaper.exe" and (exe.parent / "reaper.ini").is_file():
                return exe.parent
    finally:
        kernel.CloseHandle(process)
    return None


def resource_folder(saved: str = "") -> Path:
    if isinstance(saved, str) and saved and Path(saved).is_absolute():
        return Path(saved)
    roaming = os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming"
    return _running_portable() or Path(roaming) / "REAPER"


def _block(script: Path, newline: bytes) -> bytes:
    # Run as a separate action. Sharing __startup.lua's Lua context would couple
    # the bridge lifetime and exit handlers to the user's other startup scripts.
    path = json.dumps(str(script), ensure_ascii=False)
    body = f"""do
  local script = {path}
  if reaper.file_exists(script) and reaper.GetExtState("SoundExplorer", "BridgeRunning") ~= "1" then
    local id = reaper.AddRemoveReaScript(true, 0, script, true)
    if id and id > 0 then reaper.Main_OnCommand(id, 0) end
  end
end
""".encode()
    tag = hashlib.sha256(body).hexdigest()[:16].encode()
    return (BEGIN + b" " + tag + b"\n" + body + END + b"\n").replace(b"\n", newline)


def _edit(data: bytes, script: Path | None) -> bytes:
    if b"\x00" in data:
        raise BridgeInstallError("Unsupported __startup.lua encoding. Check the file in REAPER.")
    prefix = codecs.BOM_UTF8 if data.startswith(codecs.BOM_UTF8) else b""
    content = data[len(prefix) :]
    newline = b"\r\n" if b"\r\n" in content else b"\n"
    block = _block(script, newline) if script else b""
    if BEGIN in content or END in content:
        error = BridgeInstallError("The SoundExplorer startup block was edited or duplicated. Check __startup.lua.")
        if content.count(BEGIN) != 1 or content.count(END) != 1:
            raise error
        before, _, tail = content.partition(BEGIN)
        middle, _, after = tail.partition(END)
        tag, _, body = middle.replace(b"\r\n", b"\n").partition(b"\n")
        if (
            (before and not before.endswith(b"\n"))
            or (after and not after.startswith((b"\r\n", b"\n")))
            or tag != b" " + hashlib.sha256(body).hexdigest()[:16].encode()
        ):
            raise error
        return prefix + before + block + after.removeprefix(b"\r\n" if after.startswith(b"\r\n") else b"\n")
    if not script:
        return data
    if BRIDGE.encode().lower() in content.lower():
        raise BridgeInstallError("An existing Bridge launcher was found. Review __startup.lua before installing.")
    # Insert before any top-level return in the existing script. Never re-encode it.
    return prefix + block + content


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def configure_startup(resource: Path, script: Path | None) -> bool:
    """Enable or update startup, or disable it when script is None. Return whether it changed."""
    if not resource.is_absolute() or not (resource / "reaper.ini").is_file():
        raise BridgeInstallError("Choose the REAPER resource folder containing reaper.ini.")
    if script is not None and (not script.is_absolute() or script.name != BRIDGE or not script.is_file()):
        raise BridgeInstallError("Bridge file missing. Repair the SoundExplorer installation.")
    startup = resource / "Scripts" / "__startup.lua"
    if startup.is_symlink():
        raise BridgeInstallError("The startup file is a symbolic link. Check the REAPER resource folder.")
    try:
        original = _read(startup)
        updated = _edit(original or b"", script)
        if updated == (original or b""):
            return False
        startup.parent.mkdir(exist_ok=True)
        with temporary_sibling(startup) as pending:
            pending.write_bytes(updated)
            if original and BEGIN not in original:
                digest = hashlib.sha256(original).hexdigest()[:16]
                backup = startup.with_name(f"__startup.lua.soundexplorer-{digest}.bak")
                if not backup.exists():
                    with backup.open("xb") as output:
                        output.write(original)
                if backup.read_bytes() != original:
                    raise BridgeInstallError("Could not verify the startup backup. Check the Scripts folder.")
            if _read(startup) != original:
                raise BridgeInstallError("The startup script changed. Try again.")
            pending.replace(startup)
        return True
    except OSError:
        raise BridgeInstallError("Could not update __startup.lua. Check folder permissions and try again.") from None
