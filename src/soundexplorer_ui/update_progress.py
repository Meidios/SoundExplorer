"""Shared progress treatment. The standalone helper never opens a media workspace."""

import json
import sys
import threading
from pathlib import Path

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from soundexplorer_ui import theme
from soundexplorer_ui.i18n import tr


def label(text, name=""):
    widget = QLabel()
    widget.setObjectName(name)
    widget.setTextFormat(Qt.PlainText)
    widget.setWordWrap(True)
    widget.setText(text)
    return widget


class UpdateProgress(QWidget):
    def __init__(self):
        super().__init__()
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(9)
        row = QHBoxLayout()
        self.message = label("", "supportHeading")
        self.amount = label("", "secondary")
        self.amount.setWordWrap(False)
        row.addWidget(self.message, 1)
        row.addWidget(self.amount)
        box.addLayout(row)
        self.bar = QProgressBar()
        self.bar.setObjectName("updateProgress")
        self.bar.setFixedHeight(8)
        self.bar.setTextVisible(False)
        box.addWidget(self.bar)

    def display(self, text, received=None, size=None):
        self.message.setText(text)
        self.bar.setAccessibleName(text)
        if received is None:
            self.amount.clear()
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, size)
            self.bar.setValue(received)
            self.amount.setText(f"{received / 1048576:.1f} / {size / 1048576:.1f} MiB   {100 * received // size}%")


class InstallWindow(QDialog):
    stage = Signal(str)
    finished_install = Signal(str)

    def __init__(self, settings):
        super().__init__()
        self.setWindowFlags(Qt.Dialog | Qt.CustomizeWindowHint | Qt.WindowTitleHint)
        self.setWindowTitle(tr("SoundExplorer Update"))
        self.setWindowIcon(QIcon(str(Path(getattr(sys, "_MEIPASS", ".")) / "icon.ico")))
        theme.apply_window_theme(self, settings)
        self.setFixedWidth(max(440, self.fontMetrics().height() * 24))
        box = QVBoxLayout(self)
        box.setContentsMargins(24, 20, 24, 24)
        self.progress = UpdateProgress()
        box.addWidget(self.progress)
        self.stage.connect(self.show_stage)
        self.finished_install.connect(self.finish)
        self.active = True

    @Slot(str)
    def show_stage(self, text):
        self.progress.display(text)
        self.show()

    def reject(self):
        if not self.active:
            super().reject()

    @Slot(str)
    def finish(self, error):
        self.active = False
        if not error or not self.isVisible():
            # Before handoff the original dialog reports preparation failures and offers Retry.
            QApplication.exit(0)
            return
        self.progress.hide()
        self.layout().addWidget(label(error))
        close = QPushButton(tr("Close"))
        close.clicked.connect(self.reject)
        self.layout().addWidget(close, 0, Qt.AlignRight)
        self.show()

    def run(self, args):
        from soundexplorer_services.update_install import UpdateError, apply_update

        try:
            apply_update(*args, self.stage.emit)
        except UpdateError as exc:
            self.finished_install.emit(str(exc))
        except Exception:
            self.finished_install.emit(tr("Could not complete the update. Open SoundExplorer to check its version."))
        else:
            self.finished_install.emit("")


def run_helper(args):
    if len(args) != 5 or sys.platform != "win32" or not getattr(sys, "frozen", False):
        return 2
    try:
        settings = json.loads(args[-1])
        if not isinstance(settings, dict):
            return 2
    except ValueError:
        return 2
    app = QApplication([sys.executable])
    app.setStyle("Fusion")
    window = InstallWindow(settings)
    threading.Thread(target=window.run, args=(args[:-1],), name="SoundExplorer install").start()
    return app.exec()


if __name__ == "__main__":
    if sys.argv[1:2] != ["--install-update"]:
        sys.exit(2)
    sys.exit(run_helper(sys.argv[2:]))
