from PySide6.QtCore import QEventLoop, Qt
from PySide6.QtWidgets import QMessageBox, QProgressDialog

from soundexplorer_services.file_tasks import MetadataTask

from .i18n import tr


def apply_metadata(dialog, fields, *, fill=(), changes=None):
    targets = [(fp, dialog.sources.get(fp) or dialog.db.path) for fp in dialog.file_paths
               if changes is None or fp in changes]
    worker = MetadataTask(targets, fields, fill=fill, changes=changes)
    progress = QProgressDialog(tr("Writing metadata…"), tr("Cancel"), 0, len(targets), dialog)
    progress.setWindowTitle(tr("Metadata"))
    progress.setWindowModality(Qt.WindowModal)
    progress.setMinimumDuration(250)
    progress.setValue(0)
    loop = QEventLoop()

    def advance(done):
        if not worker.isInterruptionRequested():
            progress.setLabelText(tr("Writing metadata  ·  {0:,} of {1:,} processed", done, len(targets)))
            progress.setValue(done)

    worker.progressed.connect(advance, Qt.QueuedConnection)
    progress.canceled.connect(worker.requestInterruption)
    worker.finished.connect(loop.quit)
    dialog.setEnabled(False)
    progress.setEnabled(True)
    try:
        worker.start()
        loop.exec()
        worker.wait()
    finally:
        progress.reset()
        progress.deleteLater()
        dialog.setEnabled(True)
    remaining = len(targets) - worker.processed
    counts = tr("{0:,} of {1:,} files written", worker.written, len(targets))
    errors = len(worker.failures)
    details = tr("{0:,} {1}  ·  {2:,} skipped  ·  {3:,} unprocessed", errors, tr("error") if errors == 1 else tr("errors"), worker.skipped, remaining)
    if worker.warnings:
        details += tr("  ·  {0:,} backup cleanup warnings", len(worker.warnings))
    dialog.write_summary = f"{counts}  ·  {details}"
    if worker.failures or worker.warnings or remaining or worker.written != len(targets):
        report = QMessageBox(dialog)
        report.setWindowTitle(tr("Metadata write"))
        report.setText(counts)
        report.setInformativeText(
            details + (tr("\nCanceled between files. Completed writes are retained.") if remaining else "")
        )
        if worker.failures or worker.warnings:
            report.setDetailedText("\n".join(worker.failures + worker.warnings))
        report.exec()
    return worker.written > 0
