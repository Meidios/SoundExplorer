"""Exercise QDrag against a second window, without moving the Windows pointer."""

import os
import subprocess
import sys
import time
from pathlib import Path


def test_drop_files_and_regions_into_another_qt_window(tmp_path):
    # The offscreen plugin rejects every drop. Qt's minimal plugin processes
    # the real drag loop and target events in an isolated application.
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), str(tmp_path)],
        env=dict(os.environ, QT_QPA_PLATFORM="minimal", PYTHONPATH=str(root / "src")),
        check=True,
        timeout=30,
    )


def verify_delivery(root):
    import numpy as np
    import soundfile as sf
    from PySide6.QtCore import QItemSelectionModel, QPoint, Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QWidget

    from soundexplorer_ui.results import COL_FILENAME, DEFAULT_COL_ORDER, FileTable
    from soundexplorer_ui.waveform import Waveform

    app = QApplication([])
    received, entries, messages = [], [], []

    class Receiver(QWidget):
        accept_files = True

        def dragEnterEvent(self, event):
            entries.append(event.mimeData().urls())
            if self.accept_files and event.mimeData().hasUrls():
                event.acceptProposedAction()

        def dropEvent(self, event):
            paths = [Path(url.toLocalFile()) for url in event.mimeData().urls()]
            received.append((paths, [sf.info(p).frames for p in paths], event.proposedAction()))
            event.acceptProposedAction()

    target = Receiver()
    target.setAcceptDrops(True)
    target.setGeometry(400, 50, 220, 230)
    target.show()
    table = FileTable()
    table.setColumnCount(len(DEFAULT_COL_ORDER))
    table.setup_columns()
    table.setGeometry(20, 30, 340, 180)
    wave = Waveform()
    wave.setGeometry(20, 240, 340, 130)
    directory = root / "transfer"
    wave.set_transfer_dir(str(directory))
    sources = [root / name for name in ("效果 #1.wav", "效果 & 2.wav")]
    samples = np.arange(70000 * 6, dtype=np.int32).reshape(-1, 6) << 8
    for path in sources:
        sf.write(path, samples, 48000, subtype="PCM_24", format="WAVEX")
    original = sources[0].read_bytes()
    table.set_rows([{"path": str(path), "name": path.name} for path in sources])
    wave.load_summary([[0.2, -0.2]], 48000, len(samples) / 48000, str(sources[0]))
    wave.select_frames(17, 69991)

    def drop():
        # Cross the window boundary even when retrying over the same target.
        QTest.mouseMove(wave, QPoint(42, 30), 5)
        QTest.mouseMove(target, QPoint(60, 60), 5)
        QTest.mouseRelease(target, Qt.LeftButton, Qt.NoModifier, QPoint(60, 60), 5)

    def status(message):
        messages.append(message)
        if "ready" in message:
            QTimer.singleShot(5, drop)

    def gesture(widget, point, *, release=False):
        messages.clear()
        QTest.mousePress(widget, Qt.LeftButton, Qt.NoModifier, point)
        move = point + QPoint(QApplication.startDragDistance() + 10, 0)
        QTest.mouseMove(widget, move)
        if release:
            QTest.mouseRelease(widget, Qt.LeftButton, Qt.NoModifier, move)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            app.processEvents()
            if messages and messages[-1].startswith("Transfer"):
                return messages[-1]
            time.sleep(0.002)
        raise AssertionError(messages)

    for source in (table, wave):
        source.transferStatus.connect(status)
        source.show()
    app.processEvents()
    for view in (table, table.frozen):
        if view is table.frozen:
            table.horizontalScrollBar().setValue(table.horizontalScrollBar().maximum())
            table.sync_frozen()
        app.processEvents()
        assert view.isVisible()
        for row in (0, 1):
            table.selectionModel().select(
                table.model().index(row, COL_FILENAME), QItemSelectionModel.Select | QItemSelectionModel.Rows
            )
        point = view.visualRect(table.model().index(0, COL_FILENAME)).center()
        assert gesture(view.viewport(), point).startswith("Transferred 2"), messages
        assert received[-1] == (sources, [70000, 70000], Qt.CopyAction)
    bottom = wave.height() - wave.plot_height // 5
    start = QPoint(100, bottom)
    assert gesture(wave, start, release=True) == "Transfer cancelled"
    assert len(entries) == 2
    target.accept_files = False
    assert gesture(wave, start) == "Transfer cancelled"
    assert len(entries) == 3 and len(received) == 2
    assert not directory.exists() or not list(directory.iterdir())
    target.accept_files = True
    assert gesture(wave, start).startswith("Transferred ")
    assert len(received) == 3
    paths, frames, action = received[-1]
    assert frames == [69974] and action == Qt.CopyAction
    assert paths[0].parent == directory and list(directory.iterdir()) == paths
    assert np.array_equal(sf.read(paths[0], dtype="int32")[0], samples[17:69991])
    wave.load_summary([[0.2, -0.2]], 48000, len(samples) / 48000, str(sources[0]), regions=[(0.25, 0.5)])
    assert gesture(wave, start).startswith("Transferred "), messages
    assert len(received) == 4
    assert np.array_equal(sf.read(received[-1][0][0], dtype="int32")[0], samples[17500:35000])
    # The pointer crosses another range before delivery. Only the press chooses the output.
    wave.select_frames(23000, 28000)
    for x, bounds in ((100, (17500, 35000)), (125, (23000, 28000)), (150, (17500, 35000))):
        assert gesture(wave, QPoint(x, bottom)).startswith("Transferred "), messages
        assert wave.timeline.selection == (23000, 28000)
        paths, frames, action = received[-1]
        assert frames == [bounds[1] - bounds[0]] and action == Qt.CopyAction
        assert np.array_equal(sf.read(paths[0], dtype="int32")[0], samples[slice(*bounds)])
    assert sources[0].read_bytes() == original
    wave.close_transfer()


if __name__ == "__main__":
    verify_delivery(Path(sys.argv[1]))
