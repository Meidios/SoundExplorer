"""Close a workspace once, keeping its Qt receivers alive until all I/O stops."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QMessageBox

from soundexplorer_core.storage import AudioDatabase
from soundexplorer_services.file_tasks import MediaShutdown
from soundexplorer_services.waveform_jobs import FastWaveformWorker, WaveformWorker
from soundexplorer_services.workers import AnalysisCoordinator, Scanner

from .i18n import tr

_CLOSE_TIMEOUT = 10
_ANALYSIS_SAVE_ERROR = "Could not save analysis progress. Check library storage and try again."


def _save_update(preferences, layout, settings, requests, cancelled):
    """Use detached values only. SQLite connections belong to the thread opening them."""
    if cancelled.is_set() or not preferences.save_layout(None, layout, cancelled=cancelled):
        return False
    if cancelled.is_set() or not preferences.save_config(settings, cancelled=cancelled):
        return False
    return _save_scan_requests(requests, cancelled)


def _save_scan_requests(requests, cancelled):
    for path, roots in requests.items():
        if cancelled.is_set():
            return False
        db = AudioDatabase(path, worker=True)
        try:
            db.preserve_scan_requests(roots)
        finally:
            db.conn.close()
    return True


class WorkspaceLifecycle(QObject):
    def __init__(self, window, preferences):
        super().__init__(window)
        self._preferences = preferences
        self._poll = QTimer(self, interval=25)
        self._poll.timeout.connect(self._finish_pending_close)
        self.closing = False
        self.closed = False
        self.shutdown = None
        self.previous_shutdown = None
        self._handoff = None
        self._dialog = None
        self._saving = None
        self._scan_save = None
        self._deadline = 0
        self._restore_error = ""

    def _running_jobs(self):
        window = self.parent()
        jobs = (
            *window._work.jobs(),
            window._prefetch_worker,
            window.tbl.drag_check,
            window.tbl.frozen.drag_check if window.tbl.frozen else None,
            window.wav.transfer_job,
            getattr(window.createWorkspace, "drag_job", None),
            *window._wf_workers,
            *window._fast_wf_workers,
        )
        return [job for job in jobs if job and job.isRunning()]

    def _previous_io_pending(self):
        return ((self.previous_shutdown is not None and self.previous_shutdown.isRunning())
                or (self._scan_save is not None and not self._scan_save.done()))

    def _analysis_save_failed(self):
        return any(isinstance(job, AnalysisCoordinator) and job.shutdown_failed for job in self.parent()._work.jobs())

    def _finish_pending_close(self):
        if self._handoff is not None:
            error = self._update_error()
            if error or (self._dialog and self._dialog.stop.is_set()):
                self._cancel_update(error)
                return
            if self._dialog is not None:
                try:
                    self._advance_update()
                except Exception:
                    if self._handoff is None:
                        raise
                    self._cancel_update(tr("Could not stop background tasks safely. Please retry."))
                return
        if (self.shutdown is not None and self.shutdown.isRunning()) or self._previous_io_pending() or self._running_jobs():
            if self._handoff is None and not self._restore_error and time.monotonic() >= self._deadline:
                self._close_timed_out()
            return
        self._poll.stop()
        self.parent().close()

    def _close_timed_out(self):
        self._poll.stop()
        error = tr("A background task is still stopping. Check the storage connection and try closing again.")
        if self.shutdown is None:
            self._resume_workspace()
            self.parent().statusBar().showMessage(error, 10000)
        else:
            if not self._save_state():
                error = tr("Closing timed out. Some workspace settings could not be saved. Check storage and try again.")
            self._reopen_workspace(error)

    def prepare_update(self, handoff, dialog):
        from soundexplorer_services.update_install import HOST_TIMEOUT

        self._handoff = handoff
        self._dialog = dialog
        self._deadline = time.monotonic() + HOST_TIMEOUT
        self._cancel_save = Event()
        try:
            self._capture_state()
            self._capture_tabs()
            window = self.parent()
            requests = window._work.update_scan_requests()
            dialog.show_progress(tr("Saving workspace…"), None)
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="update-save")
            try:
                self._saving = pool.submit(
                    _save_update, self._preferences, deepcopy(self._layout),
                    deepcopy(window._settings), requests, self._cancel_save,
                )
            finally:
                pool.shutdown(wait=False)
            self._poll.start()
        except Exception:
            self._cancel_update(tr("Could not prepare the workspace for restart. Please retry."))

    def _update_error(self):
        if time.monotonic() >= self._deadline:
            return tr("Update timed out while saving or stopping background tasks. No update was installed.")
        if self._handoff.process.poll() is not None:
            return tr("The update helper closed. Please retry.")
        return ""

    def _advance_update(self):
        window = self.parent()
        if self._saving is not None:
            if not self._saving.done():
                return
            saved = not self._saving.exception() and self._saving.result()
            self._saving = None
            if not saved:
                self._cancel_update(tr("Could not save the workspace. Check storage and file permissions, then retry."))
                return
            self._dialog.show_progress(tr("Stopping background tasks before restarting…"), None)
            self._cancel_jobs()
        if self._running_jobs() or self._previous_io_pending():
            return
        if self._analysis_save_failed():
            self._cancel_update(tr(_ANALYSIS_SAVE_ERROR))
            return
        self._poll.stop()
        dialog, self._dialog = self._dialog, None
        dialog.show_progress(tr("Restarting SoundExplorer…"), None)
        dialog.accept()
        if not window.close() and self._handoff is not None and not self._poll.isActive():
            self._cancel_update(tr("Restart was cancelled."))

    def _cancel_update(self, error):
        self._poll.stop()
        self._cancel_save.set()
        self._saving = None
        handoff, self._handoff = self._handoff, None
        try:
            handoff.finish(False)
        except OSError:
            logging.warning(tr("The update helper could not be notified of cancellation."))
        window = self.parent()
        dialog, self._dialog = self._dialog, None
        if dialog is None:
            window.updateCapsule.session.set_install_error(error)
        if self.shutdown is not None:
            self._reopen_workspace(error)
            return
        if self.closing:
            self._resume_workspace()
        if dialog is None:
            window.updateCapsule.session.review(window)
        elif error:
            dialog.fail(error)
        else:
            dialog.busy = False
            dialog.reject()

    def _reopen_workspace(self, error):
        # Closed pools cannot be enabled again. Keep the old receivers alive
        # until their last I/O returns, without saving stale state a second time.
        self._restore_error = error
        self.closed = False
        self.parent().restore_after_failed_close(error)
        self._poll.start()

    def _resume_workspace(self):
        window = self.parent()
        self.closing = False
        window.setEnabled(True)
        window._work.resume_after_cancelled_close()
        if window.automation is not None:
            window.automation.configure()
        window._refresh()

    def _cancel_jobs(self):
        window = self.parent()
        self.closing = True
        window.ucsBrowser.close_popup()
        window._library_activation.stop()
        window.tbl.cancel_file_drag()
        if window.tbl.frozen:
            window.tbl.frozen.cancel_file_drag()
        window._work.stop_scheduling()
        window.regions.cancel()
        for job in self._running_jobs():
            if isinstance(job, (AnalysisCoordinator, Scanner, WaveformWorker, FastWaveformWorker)):
                job.cancel(shutdown=True)
            else:
                job.cancel()
        window.player.stop()
        window._audition.pause_for_shutdown()
        window.wav.pause_reads()
        if window.automation is not None:
            window.automation.pause()

    def _stop(self):
        window = self.parent()
        if not self.closing:
            if getattr(window, "local_search", None):
                window.local_search.reject()
            if getattr(window, "ucs_review", None):
                window.ucs_review.reject()
            self._capture_state()
            self._deadline = time.monotonic() + _CLOSE_TIMEOUT
            requests = window._work.update_scan_requests()
            self._cancel_jobs()
            if requests:
                pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="save-scans")
                self._scan_save = pool.submit(_save_scan_requests, requests, Event())
                pool.shutdown(wait=False)
            if self._running_jobs() or self._previous_io_pending():
                self._poll.start()
                window.setEnabled(False)
                window.statusBar().showMessage(
                    tr("Stopping background tasks before closing…"), (_CLOSE_TIMEOUT + 1) * 1000
                )
                return
        if self._scan_save is not None:
            saved, self._scan_save = self._scan_save, None
            if saved.exception() or not saved.result():
                self._resume_workspace()
                window.statusBar().showMessage(tr("Could not save pending scans. Check library storage and retry."), 10000)
                return
        if self._analysis_save_failed():
            self._resume_workspace()
            window.statusBar().showMessage(tr(_ANALYSIS_SAVE_ERROR), 10000)
            return
        window.ucs_mgr.stop_updates()
        self.shutdown = MediaShutdown()
        window._work.gpu_analysis.close(self.shutdown)
        if window.automation is not None:
            window.automation.close(self.shutdown)
        window.dbmgr.close_path_checks(stop_pool=self.shutdown.stop_pool)
        window.clips.timer.stop()
        window.clips.loader.close(self.shutdown)
        window._cover_delegate.close(self.shutdown)
        window.space.shutdown(self.shutdown)
        if window.createWorkspace is not None:
            window.createWorkspace.release_audio()
        window._results.close(self.shutdown)
        window._audition.close(self.shutdown)
        window.wav.stop_reads(self.shutdown)
        window._wave_store.close(self.shutdown)
        window.player.close(self.shutdown)
        self.shutdown.start()
        # Keep idle closes synchronous. A blocked file read must never hold the GUI.
        if not self.shutdown.wait(5):
            self._poll.start()
            window.setEnabled(False)
            message = (
                tr("Stopping background tasks before restarting…")
                if self._handoff is not None
                else tr("Waiting for background tasks to stop before closing…")
            )
            window.statusBar().showMessage(message, max(1000, int((self._deadline - time.monotonic() + 1) * 1000)))

    def can_close(self):
        if self.closed:
            return True
        if self._dialog is not None or self._poll.isActive():
            return False
        if self.shutdown is None:
            self._stop()
        if self.shutdown is None or self._poll.isActive():
            return False
        window = self.parent()
        self.closed = True
        window.wav.close_transfer()
        if self._handoff is None and not self._restore_error and not self._save_state():
            QMessageBox.warning(
                window,
                tr("Workspace not fully saved"),
                tr("Some settings or layout changes could not be saved. Check free space and write permissions in the configuration folder before restarting."),
            )
        return True

    def finish_close(self, event):
        if self._handoff is None:
            return
        error = self._update_error()
        if error or not event.isAccepted():
            event.ignore()
            self._cancel_update(error or tr("Restart was cancelled."))
            return
        try:
            self._handoff.finish(True)
        except OSError:
            event.ignore()
            self._cancel_update(tr("Could not submit the update. Please retry."))
        else:
            self._handoff = None

    def _capture_state(self):
        window = self.parent()
        self._layout = window._gather_layout()
        window._settings.update(volume_percent=window.volSld.value(), match_enabled=window.player.options.match)

    def _capture_tabs(self):
        window = self.parent()
        self._layout["name"] = tr("Auto-save")
        window._capture_tab()
        window._settings["locked_tabs"] = [t.serialize() for t in window._tabs if t.locked]

    def _save_state(self):
        self._capture_tabs()
        layout_saved = self._preferences.save_layout(None, self._layout)
        settings_saved = self._preferences.save_config(self.parent()._settings)
        return settings_saved and (layout_saved or self._preferences.layout_error)
