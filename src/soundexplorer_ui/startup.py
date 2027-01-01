"""Native application startup. Importing the workspace must not create a QApplication."""

import ctypes
import os
import sys
from pathlib import Path
from threading import Timer

from PySide6.QtCore import QLockFile, Qt, QTimer
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QApplication

WINDOWS_APP_USER_MODEL_ID = "SoundExplorer"


def lock_storage(directory):
    """Hold until the last database connection has shut down, even during updates."""
    lock = QLockFile(str(Path(directory) / ".soundexplorer-writer.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(150):
        if lock.error() == QLockFile.LockError.LockFailedError:
            raise BlockingIOError("Storage already in use")
        raise PermissionError("Cannot lock storage")
    return lock


def create_application(argv):
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(WINDOWS_APP_USER_MODEL_ID)
        except (AttributeError, OSError):
            pass
    app = QApplication(argv)
    app.setStyle("Fusion")
    if app.platformName() == "windows":
        # A writing-system query populates the font metadata needed by the
        # first multi-family stylesheet. Let PortAudio enter native device
        # discovery before competing for the GIL. Never delay a fast import
        # just to start the timer. Only QFontDatabase runs off the UI thread.
        warmup = Timer(0.1, QFontDatabase.families, (QFontDatabase.WritingSystem.Latin,))
        warmup.start()
        try:
            import sounddevice  # noqa: F401 -- initialize PortAudio on the main thread
        finally:
            warmup.cancel()
            warmup.join()
    return app


def prepare_offscreen_check(args):
    """Never fall back to normal application paths or a desktop platform in this mode."""
    from soundexplorer_core.runtime import RuntimePaths
    from soundexplorer_core.safety import read_object

    if args != ["--check-offscreen"]:
        raise SystemExit(2)
    base = Path.cwd().resolve() / "beta-runtime"
    for kind, leaf in (("DATA", "data-home"), ("LEGACY", "empty-legacy"), ("TRANSFER", "transfer")):
        path = os.environ.get(f"SOUNDEXPLORER_{kind}_HOME")
        if not path or Path(path).resolve() != base / leaf:
            raise SystemExit(2)
    try:
        config = read_object(RuntimePaths.discover().config_file)
    except (OSError, ValueError, RecursionError):
        raise SystemExit(2) from None
    if config.get("auto_play") is not False or any(
        config.get(key) for key in ("db_dir", "cache_dir", "transfer_dir", "locked_tabs")
    ):
        raise SystemExit(2)
    os.environ["QT_QPA_PLATFORM"] = "offscreen"


def check_workspace(app, window):
    """Exercise startup, interrupted scan recovery and normal close in the audio check kit."""
    # Exercise the packaged SciPy extension without opening an audio device.
    import numpy as np

    from soundexplorer_core.processing import Band, Processing, Processor

    impulse = np.zeros((256, 2), np.float32)
    impulse[0, 1] = 0.5
    filtered = Processor(Processing((Band(1000, 6),), 2), 48000, 2).process(impulse)
    if filtered.shape != (256, 1) or not np.isfinite(filtered).all() or filtered[0, 0] <= 0.5:
        raise RuntimeError("EQ and channel routing check failed")

    window.setAttribute(Qt.WA_DontShowOnScreen)
    window.show()
    poll = QTimer(window, interval=50)
    ready = False

    def try_close():
        nonlocal ready
        if window._scan_active or window._analysis_coordinator or window._search._busy:
            return
        if not window.tbl.rowCount() or window.db.has_pending_analysis():
            return
        poll.stop()
        window.tbl.viewport().repaint()
        ready = not window.windowIcon().pixmap(32, 32).isNull() and not window.player.ok
        window.close()

    poll.timeout.connect(try_close)
    # LibraryWork handles recovery first, including starting any queued scan.
    window._search.recovery.connect(lambda *_: poll.start(), Qt.QueuedConnection)
    QTimer.singleShot(60_000, window, window.close)
    result = app.exec()
    return result or int(not (ready and window._closed))
