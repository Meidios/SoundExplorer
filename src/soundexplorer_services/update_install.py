"""Windows per-user upgrade and housekeeping for the installed application's cache."""

import hashlib
import json
import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from soundexplorer_core import __version__

from . import updates
from .updates import Cancelled, UpdateError

UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{E19335C1-3565-4A8F-AC0C-8A0D5AE7C1E0}_is1"
WORKER = "SoundExplorer.Update.exe"
THEME_KEYS = ("theme", "font_size", "font_family", "accent_color", "graphite_accent_color", "signal_accent_color")
# The host must give up before the helper stops listening for a commit.
HOST_TIMEOUT = 120
COMMIT_TIMEOUT_MS = 300_000


def update_root():
    return Path(os.environ["LOCALAPPDATA"]) / "SoundExplorer" / "Updates"


def installed_app(version):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL) as key:
            directory = Path(winreg.QueryValueEx(key, "InstallLocation")[0])
            current = winreg.QueryValueEx(key, "DisplayVersion")[0]
        exe = directory / "SoundExplorer.exe"
        if (
            directory.is_absolute() and current == version and exe.is_file()
            and not exe.is_symlink() and _app_version(exe) == version
        ):
            return exe.resolve(strict=True)
    except OSError:
        pass
    raise UpdateError("Could not verify the installed version of SoundExplorer.")


def check_host():
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        raise UpdateError("Automatic installation requires the installed Windows app.")
    if installed_app(__version__) != Path(sys.executable).resolve():
        raise UpdateError("Open the installed copy of SoundExplorer to update it.")


@contextmanager
def read_locked(path):
    """Keep the verified file open without write/delete sharing until the child exits."""
    import _winapi
    import msvcrt

    if path.is_symlink() or path.resolve(strict=True) != path.absolute():
        raise UpdateError("Use a local update folder without redirected files.")
    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 1, 0, _winapi.OPEN_EXISTING, 0, 0)
    with os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY), "rb") as stream:
        yield stream


def child_environment():
    # The installer and restarted process must outlive the original one-file extraction.
    env = os.environ.copy()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    for name in ("QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "QML2_IMPORT_PATH"):
        env.pop(name, None)
    return env


@contextmanager
def cache_access(root):
    """Serialize cache replacement and housekeeping across installed instances."""
    from PySide6.QtCore import QLockFile

    root.mkdir(parents=True, exist_ok=True)
    if root.resolve(strict=True) != root.absolute():
        raise UpdateError("Use a local update folder without redirected files.")
    lock = QLockFile(str(root / "cache.lock"))
    if not lock.tryLock(0):
        raise UpdateError("The update cache is in use. Please retry.")
    try:
        yield
    finally:
        lock.unlock()


def cleanup_update_cache(root):
    """Remove artifacts owned by a completed update, while keeping user downloads."""
    for path in (root / updates.CACHED_INSTALLER, root / "latest.json"):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # Keep the signed manifest if the installer is still locked. The
            # installed app can verify ownership and retry on its next launch.
            return False
    return True


def _app_version(path, filenames=("SoundExplorer.exe",)):
    if os.name != "nt":
        return ""
    import win32api

    prefix = r"\StringFileInfo\040904B0"
    try:
        name = win32api.GetFileVersionInfo(str(path), prefix + r"\OriginalFilename")
        product = win32api.GetFileVersionInfo(str(path), prefix + r"\ProductName")
        version = win32api.GetFileVersionInfo(str(path), prefix + r"\ProductVersion")
        if name in filenames and product == "SoundExplorer":
            updates.version_number(version)
            return version
    except (win32api.error, UpdateError):
        pass
    return ""


def _retired_worker(path):
    version = _app_version(path, ("SoundExplorer.exe", WORKER))
    return bool(version) and updates.version_number(version) <= updates.version_number(__version__)


def cleanup_previous_update():
    """Only the verified installed app may retire a completed or obsolete update."""
    try:
        check_host()
        root = update_root()
        if not root.is_dir():
            return
        with cache_access(root):
            manifest, setup, helper = root / "latest.json", root / updates.CACHED_INSTALLER, root / WORKER
            if any(path.is_symlink() or path.is_junction() for path in (manifest, setup, helper)):
                return
            if manifest.is_file():
                with manifest.open("rb") as stream:
                    release = updates.verify_manifest(stream.read(updates.MAX_MANIFEST + 1))
                if release.phase() == "available":
                    return
                if setup.exists():
                    with setup.open("rb") as stream:
                        if not updates.check_file(stream, release, lambda: False):
                            return
                if not cleanup_update_cache(root):
                    return
            elif setup.exists():
                return
            if helper.is_file() and _retired_worker(helper):
                # Windows refuses to unlink an executing image. Leave it for
                # the next startup if its one-file launcher hasn't exited.
                helper.unlink()
    except (OSError, UpdateError):
        return


def _event_name(token, kind):
    return f"Local\\SoundExplorer.Update.{token}.{kind}"


class Handoff:
    """Installation requires an explicit commit and a full host exit."""

    def __init__(self):
        import _winapi

        self.token = os.urandom(16).hex()
        self.handles = ExitStack()
        self.ready, self.commit, self.cancel = [
            _event(self.handles, name, self.token, create=True) for name in ("ready", "commit", "cancel")
        ]
        self.process = None
        self._api = _winapi
        self.finished = False

    def finish(self, install):
        if self.finished:
            return
        self.finished = True
        try:
            self._api.SetEvent(self.commit if install else self.cancel)
        except OSError:
            if install:
                self._api.SetEvent(self.cancel)
            raise
        finally:
            self.handles.close()


def _event(stack, kind, token, *, create=False):
    import _winapi

    name = _event_name(token, kind)
    handle = (
        _winapi.CreateEventW(0, True, False, name)
        if create else _winapi.OpenEventW(_winapi.SYNCHRONIZE | 2, False, name)
    )
    stack.callback(_winapi.CloseHandle, handle)
    return handle


def _copy_worker(root, cancelled):
    import shutil

    source = Path(sys.executable).resolve().parent / "_internal" / WORKER
    expected = getattr(sys, "_soundexplorer_update_sha256", "")
    if not expected or _app_version(source, (WORKER,)) != __version__:
        raise UpdateError("The update helper failed verification.")
    helper = root / WORKER
    with read_locked(source) as original, NamedTemporaryFile(dir=root, suffix=".part", delete_on_close=False) as temp:
        shutil.copyfileobj(original, temp, 1024 * 1024)
        temp.flush()
        temp.seek(0)
        if hashlib.file_digest(temp, "sha256").hexdigest() != expected:
            raise UpdateError("The update helper failed verification.")
        if cancelled():
            raise Cancelled
        temp.close()
        os.replace(temp.name, helper)
    return helper, expected


def stage_helper(release, settings, cancelled):
    import _winapi

    check_host()
    updates.confirmed_release(release)
    root = update_root()
    helper, expected = _copy_worker(root, cancelled)
    with NamedTemporaryFile(dir=root, suffix=".part", delete_on_close=False) as temp:
        temp.write(release.manifest)
        temp.close()
        os.replace(temp.name, root / "latest.json")

    handoff = Handoff()
    try:
        with read_locked(helper) as copied:
            if hashlib.file_digest(copied, "sha256").hexdigest() != expected:
                raise UpdateError("The update helper failed verification.")
            if cancelled():
                raise Cancelled
            handoff.process = subprocess.Popen(
                [str(helper), "--install-update", handoff.token, str(os.getpid()), "0",
                 hashlib.sha256(release.manifest).hexdigest(), json.dumps(settings)],
                cwd=root, env=child_environment(),
            )
        for _ in range(450):
            if cancelled():
                raise Cancelled
            if handoff.process.poll() is not None:
                break
            if _winapi.WaitForSingleObject(handoff.ready, 100) == _winapi.WAIT_OBJECT_0:
                return handoff
        raise UpdateError("The update helper could not start or verify the installer. Please retry.")
    except BaseException:
        handoff.finish(False)
        raise


def installer_command(setup, application):
    return [
        str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/SP-", "/NORESTART",
        "/NOCLOSEAPPLICATIONS", "/NORESTARTAPPLICATIONS", f"/DIR={application.parent}",
    ]


def run_installer(setup, application, version, *, launch=True):
    result = subprocess.run(installer_command(setup, application), cwd=setup.parent, env=child_environment())
    if result.returncode != 0:
        raise UpdateError(f"Setup stopped (code {result.returncode}). Reopen SoundExplorer to retry.")
    if installed_app(version) != application:
        raise UpdateError("Setup finished but the new installation could not be verified.")
    if launch:
        subprocess.Popen([str(application)], cwd=application.parent, env=child_environment())


def apply_update(token, pid, boot_pid, manifest_hash, status):
    """No supplied executable names, install paths, commands or network access in this process."""
    import _winapi

    root = update_root()
    if Path(sys.executable).resolve() != root / WORKER or len(token) != 32 or not token.isalnum():
        raise UpdateError("Invalid update helper location or session.")
    with ExitStack() as stack:
        ready, commit, cancel = [_event(stack, name, token) for name in ("ready", "commit", "cancel")]
        hosts = []
        for process_id in ((pid, boot_pid) if int(boot_pid) else (pid,)):
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, int(process_id))
            stack.callback(_winapi.CloseHandle, handle)
            hosts.append(handle)
        application = installed_app(__version__)
        with (root / "latest.json").open("rb") as stream:
            raw = stream.read(updates.MAX_MANIFEST + 1)
        if hashlib.sha256(raw).hexdigest() != manifest_hash:
            raise UpdateError("The selected update changed.")
        release = updates.verify_manifest(raw)
        if release.phase() != "available":
            raise UpdateError("The selected version is no longer newer.")
        setup = root / updates.CACHED_INSTALLER
        with read_locked(setup) as stream:
            if not updates.check_file(stream, release, lambda: False):
                raise UpdateError("The installer failed verification.")
            _winapi.SetEvent(ready)
            if _winapi.WaitForMultipleObjects([commit, cancel, *hosts], False, COMMIT_TIMEOUT_MS) != 0:
                return
            status("Waiting for SoundExplorer to close…")
            if _winapi.WaitForMultipleObjects(hosts, True, 120_000) != 0:
                raise UpdateError("SoundExplorer is still running. No files were installed.")
            if application != installed_app(__version__):
                raise UpdateError("The installation changed while preparing to update.")
            # The host has released the cache. Keep other instances from staging
            # another release between the last check and post-install cleanup.
            stack.enter_context(cache_access(root))
            status("Verifying installer…")
            with (root / "latest.json").open("rb") as manifest:
                if manifest.read(updates.MAX_MANIFEST + 1) != raw:
                    raise UpdateError("The selected update changed.")
            stream.seek(0)
            if not updates.check_file(stream, release, lambda: False):
                raise UpdateError("The installer failed verification.")
            status(f"Installing SoundExplorer {release.version}…")
            run_installer(setup, application, release.version, launch=False)
        status("Cleaning downloaded installer…")
        cleanup_update_cache(root)
        subprocess.Popen([str(application)], cwd=application.parent, env=child_environment())
