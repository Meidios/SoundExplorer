"""Run cancellable I/O in a modal progress dialog, retaining ownership until exit."""
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import QDialog, QLabel, QMessageBox, QProgressBar, QPushButton, QVBoxLayout

from .i18n import tr


class BatchWorker(QThread):
    progress = Signal(int, int, str)

    def __init__(self, operation, parent):
        super().__init__(parent)
        self.operation = operation
        self.result = None
        self.error = None

    def cancel(self):
        self.requestInterruption()

    def check(self):
        if self.isInterruptionRequested():
            raise InterruptedError

    def run(self):
        try:
            self.result = self.operation(self)
        except InterruptedError:
            self.error = tr("Operation stopped.")
        except Exception as error:
            self.error = str(error) or type(error).__name__


class BatchDialog(QDialog):
    worker_type = BatchWorker

    def __init__(self, parent, title, operation):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.task = self.worker_type(operation, self)
        self.cancel = QPushButton(tr("Cancel"))
        self.cancel.clicked.connect(self.reject)
        self.setup_ui(title)
        self.task.progress.connect(self.update_progress)
        self.task.finished.connect(self.accept)

    def setup_ui(self, title):
        self.resize(460, 120)
        layout = QVBoxLayout(self)
        self.message = QLabel(title)
        self.message.setTextFormat(Qt.PlainText)
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        layout.addWidget(self.bar)
        layout.addWidget(self.cancel)

    def update_progress(self, current, total, title):
        self.message.setText(title)
        self.bar.setRange(0, total)
        self.bar.setValue(current)

    def reject(self):
        if self.task.isRunning():
            self.task.requestInterruption()
            self.cancel.setText(tr("Stopping…"))
            self.cancel.setEnabled(False)
        else:
            super().reject()


def run_job(parent, title, operation, *, dialog_type=BatchDialog):
    dialog = dialog_type(parent, title, operation)
    dialog.task.start()
    dialog.exec()
    dialog.task.wait()
    result = dialog.task.result
    if dialog.task.error:
        QMessageBox.warning(parent, title, dialog.task.error)
    dialog.deleteLater()
    return result
