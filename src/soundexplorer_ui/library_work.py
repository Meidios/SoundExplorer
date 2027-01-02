"""Schedule library jobs by source disk and route their UI signals by owner."""

import logging
import os
import threading
from collections import deque

from PySide6.QtCore import QEvent, QObject, QTimer

from soundexplorer_core.safety import error_code, library_id
from soundexplorer_core.storage import AudioDatabase, is_network_path
from soundexplorer_services.gpu_analysis import GpuAnalysis
from soundexplorer_services.library_disks import DiskProbe, LibraryJob, conflicts
from soundexplorer_services.workers import AnalysisCoordinator, Scanner

from .i18n import tr


class LibraryWork(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.scanner = None
        self._recovered_db_paths = set()
        self.recovery_token = 0
        self._recovery_pending = False
        self.analysis = None
        self.gpu_analysis = GpuAnalysis(window._settings.get("enable_gpu_analysis", True))
        self._gpu_frame = None
        self._gpu_idle = QTimer(self, singleShot=True)
        self._gpu_idle.timeout.connect(self._warm_gpu_when_idle)
        self._analysis_changed_paths = set()
        self._active = {}  # Database path -> Scanner or AnalysisCoordinator, until finished.
        self._scan_queue = {}
        self._folder_adds = {}  # Folder picks and verified scan directories by library.
        self._probes = {}
        self._disks = {}
        self._paused_libraries = set()
        self._parallel_limit = max(2, min(4, (os.process_cpu_count() or 1) // 6))
        self._disk_order = {}
        self._analysis_queue = deque()
        self._analysis_states = {}
        self._spinner_frame = 0
        self.analysis_io_pause = threading.Event()
        self.waveform_io_pause = threading.Event()
        self.scan_active = False
        self._scan_paths = set()
        self._analysis_refresh_timer = QTimer(self, singleShot=True, interval=500)
        self._analysis_refresh_timer.timeout.connect(self.flush_analysis)
        self._scan_refresh_timer = QTimer(self, singleShot=True, interval=150)
        self._scan_refresh_timer.timeout.connect(self._refresh_during_scan)
        self._spinner_timer = QTimer(self, interval=90)
        self._spinner_timer.timeout.connect(self._advance_spinner)
        self._spinner_timer.start()
        self.resume_timer = QTimer(self, singleShot=True)
        self.resume_timer.timeout.connect(window._resume_interrupted_work)
        window._search.recovery.connect(self.recovery_ready)
        window.tbl.model().thumbnailRequested.connect(self._prioritize_visible)
        window.tbl.verticalScrollBar().valueChanged.connect(self._yield_to_input)
        window.tbl.horizontalScrollBar().valueChanged.connect(self._yield_to_input)
        window.tbl.selectionModel().currentChanged.connect(self._yield_to_input)
        window.inp.textEdited.connect(self._yield_to_input)
        window.player.playbackStateChanged.connect(self.update_pauses)
        self.watch_timer = QTimer(self, interval=60000)
        self.watch_timer.timeout.connect(self.check_watch)
        window._search.watched.connect(self.rescan_changes)
        self.watch_timer.start()
        if self.gpu_analysis.needs_warmup():
            self._gpu_frame = QTimer(self, singleShot=True)
            self._gpu_frame.timeout.connect(self._after_first_paint)
            window.installEventFilter(self)

    @staticmethod
    def _path_key(path):
        return os.path.normcase(os.path.abspath(path))

    def _library_entries(self):
        window = self.parent()
        entries = []
        for name in window.dbmgr.list_libs():
            try:
                path = window.dbmgr.library_path(name)
            except (OSError, KeyError):
                continue
            if path:
                entries.append((name, path))
        return entries

    def _advance_spinner(self):
        if not self._analysis_states:
            return
        for job in self._active.values():
            if isinstance(job, AnalysisCoordinator):
                job.record_ui_tick()
        self._spinner_frame = (self._spinner_frame + 1) % 12
        window = self.parent()
        refresh = getattr(window, "_refresh_library_analysis_indicators", None)
        if refresh is not None:
            refresh(self._spinner_frame)

    def analysis_status(self, path):
        return self._analysis_states.get(self._path_key(path)) if path else None

    def busy(self, path):
        return (path in self._active or path in self._scan_queue
                or any(request.path == path for request in self._probes))

    def _set_analysis_state(self, db_path, state, *, label="", done=0, total=0, current=""):
        key = self._path_key(db_path)
        previous = self._analysis_states.get(key)
        self._analysis_states[key] = {
            "state": state,
            "label": label,
            "done": int(done or 0),
            "total": int(total or 0),
            "current": current or "",
        }
        # Publish transitions immediately. The animation timer also coalesces
        # fast per-file updates across all disks into one sidebar refresh.
        if previous and previous["state"] == state and previous["total"] == total and state != "queued":
            return
        window = self.parent()
        refresh = getattr(window, "_refresh_library_analysis_indicators", None)
        if refresh is not None:
            refresh(self._spinner_frame)

    def _clear_analysis_state(self, db_path):
        self._analysis_states.pop(self._path_key(db_path), None)
        window = self.parent()
        refresh = getattr(window, "_refresh_library_analysis_indicators", None)
        if refresh is not None:
            refresh(self._spinner_frame)

    def _queue_analysis_path(self, db_path, *, front=False, label="Background analysis · waiting in queue"):
        if not db_path:
            return
        key = self._path_key(db_path)
        for queued in tuple(self._analysis_queue):
            if self._path_key(queued) == key:
                self._analysis_queue.remove(queued)
                break
        if front:
            self._analysis_queue.appendleft(db_path)
        else:
            self._analysis_queue.append(db_path)
        self._set_analysis_state(db_path, "queued", label=label)

    def _remove_queued_path(self, db_path):
        key = self._path_key(db_path)
        self._analysis_queue = deque(
            path for path in self._analysis_queue if self._path_key(path) != key
        )

    def discard_library(self, db_path):
        """Drop queued UI state after a catalogued Library is removed."""
        self._remove_queued_path(db_path)
        self._scan_queue.pop(db_path, None)
        self._folder_adds.pop(db_path, None)
        self._paused_libraries.discard(db_path)
        self._disk_order.pop(db_path, None)
        self._clear_analysis_state(db_path)

    def _has_pending_analysis(self, db_path):
        window = self.parent()
        if self._path_key(db_path) == self._path_key(window.db.path):
            try:
                return window.db.has_pending_analysis()
            except Exception:
                return False
        try:
            db = AudioDatabase(db_path, worker=True)
            try:
                return db.has_pending_analysis()
            finally:
                db.conn.close()
        except Exception as error:
            logging.getLogger("soundexplorer.analysis").warning(
                "Cannot inspect pending analysis library=%s (%s)", library_id(db_path), error_code(error)
            )
            return False

    def _recover_library(self, db_path):
        window = self.parent()
        recovered = {}
        try:
            if self._path_key(db_path) == self._path_key(window.db.path):
                recovered = window.db.recover_interrupted_work()
            else:
                db = AudioDatabase(db_path, worker=True)
                try:
                    recovered = db.recover_interrupted_work()
                    roots = tuple(row[0] for row in db.conn.execute(
                        "SELECT root FROM scan_sessions WHERE status IN ('interrupted','cancelled') ORDER BY root"
                    ))
                    if roots:
                        self._queue_scan(LibraryJob(db_path, roots, True))
                finally:
                    db.conn.close()
        except Exception as error:
            logging.getLogger("soundexplorer.recovery").warning(
                "Cannot recover library work library=%s (%s)", library_id(db_path), error_code(error)
            )
        return recovered

    def _enqueue_pending_libraries(self, preferred=None):
        """Discover pending jobs in every registered Library and keep order."""
        entries = self._library_entries()
        preferred_key = self._path_key(preferred) if preferred else None
        discovered = []
        for _name, db_path in entries:
            key = self._path_key(db_path)
            if db_path in self._active or db_path in self._scan_queue or db_path in self._paused_libraries:
                continue
            existing = next(
                (path for path in self._analysis_queue if self._path_key(path) == key), None
            )
            if existing is not None:
                if preferred_key == key:
                    self._analysis_queue.remove(existing)
                    self._analysis_queue.appendleft(existing)
                continue
            if self._has_pending_analysis(db_path):
                discovered.append(db_path)
                self._set_analysis_state(db_path, "queued", label=tr("Background analysis · waiting in queue"))
        for db_path in discovered:
            self._analysis_queue.append(db_path)
        if preferred_key:
            preferred_path = next(
                (path for path in self._analysis_queue if self._path_key(path) == preferred_key), None
            )
            if preferred_path is not None:
                self._analysis_queue.remove(preferred_path)
                self._analysis_queue.appendleft(preferred_path)

    def _report_analysis_ui(self, coordinator, label, done=0, total=0):
        window = self.parent()
        if coordinator.request.path == window.db.path:
            window.task.report(coordinator, label, done, total)
        elif window.task.owner is coordinator:
            window.task.finish(coordinator)

    def eventFilter(self, widget, event):
        if event.type() != QEvent.Paint or not widget.isVisible():
            return False
        window = self.parent()
        if widget is window:
            window.removeEventFilter(self)
            # A populated table can paint one frame after the window. Give it
            # priority, but never tie driver startup to a slow or empty query.
            if window.tbl.isVisible() and window._search._busy and not window.tbl.rowCount():
                window.tbl.viewport().installEventFilter(self)
                self._gpu_frame.start(64)
                return False
        elif window._search._busy and not window.tbl.rowCount():
            return False
        self._gpu_frame.start(0)
        return False

    def _after_first_paint(self):
        self._cancel_first_paint()
        self._warm_gpu_when_idle(after_paint=True)

    def _cancel_first_paint(self):
        if self._gpu_frame is None:
            return
        window = self.parent()
        window.removeEventFilter(self)
        window.tbl.viewport().removeEventFilter(self)
        self._gpu_frame.stop()
        self._gpu_frame.deleteLater()
        self._gpu_frame = None

    def set_gpu_enabled(self, enabled):
        self.gpu_analysis.set_enabled(enabled)
        if not enabled:
            self._cancel_first_paint()
        self._schedule_gpu_warmup()

    def _schedule_gpu_warmup(self):
        # A hidden window can finish recovery before it paints anything.
        if self._gpu_frame is not None:
            return
        if not self.parent()._closing and not self._recovery_pending and self.gpu_analysis.needs_warmup():
            self._gpu_idle.start(150)
        else:
            self._gpu_idle.stop()

    def _warm_gpu_when_idle(self, *, after_paint=False):
        window = self.parent()
        if window._closing or not self.gpu_analysis.needs_warmup():
            return
        # A drop just after painting can already be scanning. Both paths
        # submit to the same idempotent session, without waiting for it.
        if not after_paint and (self._active or self._scan_queue or self._analysis_queue):
            return
        if not window.isVisible() or window.player.playing:
            self._gpu_idle.start(1000)
            return
        owner = window.task.owner
        if after_paint and owner in (self.scanner, self.analysis):
            owner = None
        if (
            (not after_paint and (self.resume_timer.isActive() or self._recovery_pending or window._search._busy))
            or window._library_activation.isActive()
            or window._results.debounce.isActive() or owner is not None
            or window._preview.pending or window._wf_workers or window._fast_wf_workers
        ):
            self._gpu_idle.start(250)
            return
        self._gpu_idle.stop()
        self.gpu_analysis.warm_up()

    def watching(self):
        window = self.parent()
        return not (window._closing or self.scanning(window.db.path) or window.player.playing) and (
            window.db.path in window._settings.get("watched_databases", [])
        )

    def check_watch(self):
        window = self.parent()
        if self.watching():
            window._search.watch(window.db.path, Scanner.EXTS)

    def rescan_changes(self, database, roots):
        if self.watching() and self.parent().db.path == database:
            self.start_scan(roots)

    def _discard_batches(self):
        self._scan_refresh_timer.stop()
        self._analysis_refresh_timer.stop()
        self._scan_paths.clear()
        self._analysis_changed_paths.clear()

    def scanning(self, path):
        return path in self._scan_queue or isinstance(self._active.get(path), Scanner)

    def jobs(self):
        jobs = (*self._active.values(), *self._probes.values(), self.scanner, self.analysis)
        return tuple(dict.fromkeys(job for job in jobs if job is not None))

    def update_scan_requests(self):
        """Snapshot queued and not-yet-registered paths without touching media."""
        requests = {path: list(job.roots) for path, job in self._scan_queue.items() if job.roots}
        for path, job in self._active.items():
            if isinstance(job, Scanner) and job.requested_roots and job.isRunning() and not job._manual_stop:
                requests.setdefault(path, []).extend(job.requested_roots)
        return requests

    def resume_after_cancelled_close(self):
        window = self.parent()
        for request in tuple(self._scan_queue.values()):
            self._set_analysis_state(request.path, "queued", label=tr("Scan · waiting in queue"))
        for path, job in tuple(self._active.items()):
            window.task.finish(job)
            if isinstance(job, Scanner) and not job._manual_stop and job.requested_roots and job._stop:
                self._queue_scan(LibraryJob(path, job.requested_roots, True))
            if not job.isRunning():
                self._release(job)
            elif isinstance(job, AnalysisCoordinator):
                self._queue_analysis_path(path, front=True)
        self.watch_timer.start()
        self._spinner_timer.start()
        self.update_pauses()
        self.resume_timer.start(0)

    def stop_scheduling(self):
        self._cancel_first_paint()
        self.watch_timer.stop()
        self._spinner_timer.stop()
        self.parent()._search.cancel_watch()
        self.cancel_recovery()
        # Keep queued scan requests until the close is irrevocable. A cancelled
        # close may need to launch them after a blocked analysis finally stops.
        self._disks.clear()
        self._analysis_queue.clear()
        self._analysis_states.clear()
        self._discard_batches()

    def recover(self):
        for _name, db_path in self._library_entries():
            key = self._path_key(db_path)
            if key in self._recovered_db_paths:
                continue
            recovered = self._recover_library(db_path)
            self._recovered_db_paths.add(key)
            if any(recovered.values()):
                logging.getLogger("soundexplorer.recovery").info(
                    "Recovered interrupted work: %s library=%s", recovered, library_id(db_path)
                )

    def cancel_recovery(self):
        window = self.parent()
        self._gpu_idle.stop()
        self.resume_timer.stop()
        self.recovery_token += 1
        self._recovery_pending = False
        window._search.cancel_recovery()

    def resume(self):
        window = self.parent()
        if window._closing:
            return
        self._gpu_idle.stop()
        self.recover()
        if window.db.path in self._paused_libraries or self.scanning(window.db.path):
            self.start_analysis()
            return
        self.recovery_token += 1
        self._recovery_pending = True
        window._search.request_recovery(window.db.path, self.recovery_token)

    def recovery_ready(self, token, roots, pending_ucs=False):
        window = self.parent()
        if window._closing or token != self.recovery_token:
            return
        self._recovery_pending = False
        if self.scanning(window.db.path):
            self.start_analysis()
            return
        if roots:
            window.statusBar().showMessage(tr("Resuming interrupted scan — {0} root(s)", len(roots)))
            window._start_scan(roots, recovery=True)
        elif pending_ucs:
            self._queue_scan(LibraryJob(window.db.path, (), True))
        elif roots is None:
            window.statusBar().showMessage(tr("Could not check interrupted scans. See the application log."), 10000)
        self.start_analysis()

    def library_changed(self):
        window = self.parent()
        window.space.rebuild()
        window._search.cancel_watch()
        self._discard_batches()
        self.recover()
        self._enqueue_pending_libraries(preferred=window.db.path)
        self._sync_task()
        if self._active and (window.db.path in self._analysis_queue or window.db.path in self._scan_queue):
            self._dispatch()
        # Keep unrelated disks running while checking the new selection.
        self.resume_timer.start(0)

    def _sync_task(self):
        window = self.parent()
        selected = self._active.get(window.db.path)
        owner = window.task.owner
        if isinstance(owner, (Scanner, AnalysisCoordinator)) and owner is not selected:
            window.task.finish(owner)
        analyses = [job for job in self._active.values() if isinstance(job, AnalysisCoordinator)]
        scanners = [job for job in self._active.values() if isinstance(job, Scanner)]
        self.scan_active = bool(scanners)
        self.analysis = selected if selected in analyses else next(iter(analyses), None)
        if scanners:
            self.scanner = selected if selected in scanners else scanners[0]
        count = len(self._active)
        for job in self._active.values():
            job.parallel_jobs = count
            job.foreground = job is selected
        if selected is None or selected._stop:
            return
        state = self._analysis_states.get(self._path_key(window.db.path))
        if state and window.task.owner is not selected:
            window.task.report(selected, state["label"], state["done"], state["total"])
            if selected in analyses:
                selected.prioritize(self.priority_paths())

    def _scan_keys(self, path):
        active = self._active.get(path)
        running = active.requested_roots if isinstance(active, Scanner) and not active._stop else ()
        request = self._scan_queue.get(path)
        waiting = request.roots if request else ()
        return {self._path_key(p) for p in running}, {self._path_key(p) for p in waiting}

    def add_folder(self, directory):
        """Handle the folder picker without interrupting a scan or silently scheduling it twice."""
        window = self.parent()
        window._finish_library_selection()
        if window._closing:
            return
        path = window.db.path
        directory = os.path.normpath(directory)
        key = self._path_key(directory)
        running, waiting = self._scan_keys(path)
        self._folder_adds.setdefault(path, {}).setdefault(key, directory)
        if key not in running and key not in waiting:
            self.start_scan([directory])
        self.sync_folder_status(reveal=directory)
        running, waiting = self._scan_keys(path)
        if key in waiting:
            window.statusBar().showMessage(tr("Queued for scanning: {0}", directory), 8000)
        elif key in running:
            window.statusBar().showMessage(tr("Scanning folder: {0}", directory), 8000)

    def sync_folder_status(self, *, reveal=None):
        window = self.parent()
        path = window.db.path
        folders = self._folder_adds.get(path, {})
        states = []
        if folders:
            running, waiting = self._scan_keys(path)
            for key, directory in folders.items():
                if key in waiting:
                    states.append((directory, tr("Queued")))
                elif key in running:
                    states.append((directory, tr("Scanning")))
        window.folderTree.set_scan_status(states, reveal=reveal)

    def start_scan(self, roots, *, recovery=False):
        window = self.parent()
        window._search.cancel_watch()
        normalized = list(dict.fromkeys(os.path.normpath(root) for root in roots if root))
        if window._closing or not normalized:
            return
        if not recovery:
            window._finish_library_selection()
        self.cancel_recovery()
        self._paused_libraries.discard(window.db.path)
        self._queue_scan(LibraryJob(window.db.path, tuple(normalized), recovery))
        self._dispatch()

    def _queue_scan(self, request):
        previous = self._scan_queue.get(request.path)
        if previous:
            request = LibraryJob(request.path, tuple(dict.fromkeys(previous.roots + request.roots)),
                                 previous.recovery or request.recovery)
        self._scan_queue[request.path] = request
        self._remove_queued_path(request.path)
        if not isinstance(self._active.get(request.path), Scanner):
            self._set_analysis_state(request.path, "queued", label=tr("Scan · waiting in queue"))

    def _probe_done(self):
        probe = self.sender()
        request = probe.request
        self._probes.pop(request, None)
        if not self.parent()._closing:
            if not probe.cancelled:
                self._disks[request] = probe.disks
            self._dispatch()
        probe.deleteLater()

    def _preempt(self, job, *, drain=False):
        if job._stop:
            return
        path = job.db_path
        if path not in self._scan_queue:
            if drain and job.draining:
                return
            self._queue_analysis_path(path, front=True)
        if drain:
            job.draining = True
        else:
            job.preserve_complete = True
            job.cancel()
        self.parent().task.finish(job)

    def _dispatch(self):
        """Reserve every disk in a job atomically. An unknown footprint runs alone."""
        window = self.parent()
        if window._closing:
            return
        selected = window.db.path
        waiting = list(self._scan_queue.values())
        waiting.extend(LibraryJob(path) for path in self._analysis_queue if path not in self._scan_queue)
        waiting.sort(key=lambda request: request.path != selected)
        active = [job.request for job in self._active.values()]
        wanted = set(active + waiting)
        self._disks = {key: value for key, value in self._disks.items() if key in wanted}
        if not waiting:
            if not active:
                self._schedule_gpu_warmup()
            return
        # Start a lone job immediately. Probe only on contention, on at most
        # two cancellable readers, never on the GUI or on the audio callback.
        if len(wanted) > 1:
            for request in active + waiting:
                if len(self._probes) >= 2:
                    break
                if request not in self._disks and request not in self._probes:
                    probe = DiskProbe(request, self)
                    self._probes[request] = probe
                    probe.finished.connect(self._probe_done)
                    probe.start()
        reserved = set()
        for request in waiting:
            path = request.path
            if path in self._active:
                if request.roots is not None and isinstance(self._active[path], AnalysisCoordinator):
                    self._preempt(self._active[path])
                continue
            if self._active:
                if request not in self._disks or any(j.request not in self._disks for j in self._active.values()):
                    if path == selected:
                        return
                    continue
                disks = self._disks[request]
                blocked = [j for j in self._active.values() if conflicts(disks, self._disks[j.request])]
                if path == selected:
                    # Do not throw away a directory traversal. Let a conflicting
                    # scanner finish, then start the selected library first.
                    if not blocked and len(self._active) >= self._parallel_limit:
                        blocked = [j for j in reversed(self._active.values()) if isinstance(j, AnalysisCoordinator)][:1]
                    for job in blocked:
                        if isinstance(job, AnalysisCoordinator):
                            self._preempt(job, drain=True)
                    if blocked:
                        if not disks:
                            return
                        reserved.update(disks)
                if blocked or reserved.intersection(disks):
                    continue
            if len(self._active) >= self._parallel_limit:
                break
            if request.roots is not None:
                self._scan_queue.pop(path)
                self._launch_scanner(request)
            else:
                self._remove_queued_path(path)
                if not self._has_pending_analysis(path):
                    self._clear_analysis_state(path)
                    continue
                self._launch_analysis(request)

    def _activate(self, job, request, state, label):
        self._gpu_idle.stop()
        job.request = request
        self._active[request.path] = job
        self._set_analysis_state(request.path, state, label=label)
        self._sync_task()
        self.update_pauses()
        job.finished.connect(self._job_finished)
        job.start()

    def _launch_scanner(self, request):
        window = self.parent()
        if self.scanner is not None and self.scanner not in self._active.values():
            self.scanner.deleteLater()
        # Only a path is needed. The GUI connection may retire on a tab switch.
        scanner = Scanner(list(request.roots), request, recovery=request.recovery, gpu=self.gpu_analysis)
        scanner.pause_event = self.analysis_io_pause
        scanner.first_batch = True
        scanner.filename = ""
        scanner.indexed = 0
        scanner.discoveryProgress.connect(self._on_discovery_progress)
        scanner.foldersReady.connect(self._scan_folders_ready)
        scanner.found.connect(self._scan_found)
        scanner.progress.connect(self._on_scan_progress)
        scanner.ucsProgress.connect(self._on_ucs_progress)
        scanner.batchReady.connect(self._on_scan_batch_ready)
        scanner.sourcesChanged.connect(self._invalidate_sources)
        scanner.headReady.connect(window._cache_scanned_head)
        scanner.fastReady.connect(window._cache_scanned_fast_waveform)
        scanner.detailReady.connect(window._cache_scanned_waveform)
        scanner.done.connect(self._scan_done)
        label = tr("Discovering files…") if request.roots else tr("Reading UCS metadata…")
        self._activate(scanner, request, "scanning", label)
        if request.path == window.db.path:
            self.sync_folder_status()

    def _live(self, job):
        return (not self.parent()._closing and job is not None and not job._stop
                and self._active.get(job.request.path) is job)

    def _scan_folders_ready(self, folders):
        # Recovery requests can contain both directories and individual files.
        # The worker has already checked them, including drives that may be offline.
        scanner = self.sender()
        if not self._live(scanner):
            return
        path = scanner.request.path
        known = self._folder_adds.setdefault(path, {})
        for directory in folders:
            known[self._path_key(directory)] = directory
        if path == self.parent().db.path:
            self.sync_folder_status()

    def _invalidate_sources(self, paths):
        window = self.parent()
        if self._live(self.sender()):
            for path in paths:
                window._audio_cache.discard(path)
                window._analysis_cache.pop(path, None)

    def _scan_found(self, filename, _updated):
        scanner = self.sender()
        if self._live(scanner):
            scanner.filename = filename

    def _on_discovery_progress(self, discovered, indexed):
        scanner = self.sender()
        if self._live(scanner):
            scanner.indexed = indexed

    def _on_scan_progress(self, cur, total):
        scanner = self.sender()
        if not self._live(scanner):
            return
        label = tr("Indexing {0}/{1}", cur, total) if total else tr("Discovering… {0} file(s)", cur)
        if not total and scanner.indexed:
            label += tr("  ·  {0} indexed", scanner.indexed)
        if total and scanner.filename:
            label += "  ·  " + scanner.filename
        self._set_analysis_state(scanner.db.path, "scanning", label=label, done=cur, total=total, current=scanner.filename)
        self._report_analysis_ui(scanner, label, cur, total)

    def _on_ucs_progress(self, checked):
        scanner = self.sender()
        if self._live(scanner):
            label = tr("Reading UCS metadata… {0} file(s)", checked)
            self._set_analysis_state(scanner.db.path, "scanning", label=label, done=checked)
            self._report_analysis_ui(scanner, label)

    def _on_scan_batch_ready(self, paths):
        window = self.parent()
        scanner = self.sender()
        if not self._live(scanner) or scanner.db.path != window.db.path:
            return
        self._scan_paths.update(paths)
        if scanner.first_batch:
            scanner.first_batch = False
            self._refresh_during_scan()
        elif not self._scan_refresh_timer.isActive():
            self._scan_refresh_timer.start()

    def _refresh_during_scan(self):
        window = self.parent()
        paths, self._scan_paths = self._scan_paths, set()
        if not window._closing and paths:
            window._search.refresh_paths(paths)

    def _scan_done(self, summary):
        window = self.parent()
        scanner = self.sender()
        if window._closing or self._active.get(scanner.db.path) is not scanner:
            return
        scanner.summary = summary
        if scanner.db.path != window.db.path:
            if "library_count" in summary:
                window._update_library_count(scanner.db.path, summary["library_count"])
            return
        self._scan_refresh_timer.stop()
        self._scan_paths.clear()
        updated = int(summary.get("updated", 0))
        skipped = int(summary.get("skipped", 0))
        failed = int(summary.get("failed", 0))
        elapsed = float(summary.get("elapsed_seconds", 0))
        suffix = tr(", {0} failed", failed) if failed else ""
        if summary.get("ucs_updated"):
            suffix += tr(", {0} UCS updates", summary['ucs_updated'])
        if summary.get("fatal_error"):
            window.statusBar().showMessage(tr("Scan failed — {0}", summary['fatal_error']), 15000)
        elif not summary.get("completed", False):
            window.statusBar().showMessage(tr("Scan interrupted — {0} updated, {1} unchanged{2}", updated, skipped, suffix), 8000)
        elif summary.get("ucs_only"):
            window.statusBar().showMessage(tr("UCS metadata — {0} updated{1}", updated, suffix), 8000)
        elif summary.get("unavailable"):
            window.statusBar().showMessage(
                tr("Scan path unavailable. Reconnect storage and rescan. Existing entries kept."), 10000
            )
        elif summary.get("incomplete_roots"):
            window.statusBar().showMessage(
                tr("Scan incomplete · {0} read errors. Existing entries kept. Rescan when storage is available.", failed),
                15000,
            )
        else:
            window.statusBar().showMessage(
                tr("Scan complete — {0} updated, {1} unchanged in {2:.1f}s{3}", updated, skipped, elapsed, suffix)
            )
        if summary.get("db_path") == window.db.path:
            window.space.rebuild()
            window.ucsBrowser.refresh_library()
            window._refresh()
            if not summary.get("ucs_only"):
                # The folder snapshot also updates the active library count.
                window._update_folder_tree()
        if not summary.get("ucs_only"):
            window._wave_store.prune()

    def start_analysis(self):
        window = self.parent()
        if window._closing:
            return
        self._enqueue_pending_libraries(preferred=window.db.path)
        self._dispatch()

    def _launch_analysis(self, request):
        window = self.parent()
        db_path = request.path
        coordinator = AnalysisCoordinator(
            db_path, self.analysis_io_pause, window._settings, self, gpu=self.gpu_analysis, progress_interval=0.080
        )
        coordinator.disk_order = self._disk_order.pop(db_path, None)
        coordinator.prioritize(self.priority_paths() if db_path == window.db.path else [])
        coordinator.record_ui_tick()
        coordinator.progress.connect(self._on_analysis_progress)
        coordinator.rowUpdated.connect(self.queue_row)
        coordinator.headReady.connect(window._cache_scanned_head)
        coordinator.fastReady.connect(window._cache_scanned_fast_waveform)
        coordinator.detailReady.connect(window._cache_scanned_waveform)
        coordinator.colorsReady.connect(window._on_wf_colors)
        coordinator.regionsReady.connect(window._on_wf_regions)
        coordinator.failed.connect(self._on_analysis_failed)
        coordinator.done.connect(self._on_analysis_done)
        self._activate(coordinator, request, "running", tr("Preparing background analysis…"))

    def _on_analysis_progress(self, done, total):
        coordinator = self.sender()
        if not self._live(coordinator) or coordinator.draining:
            return
        label = tr("Background analysis {0}/{1}", done, total)
        self._set_analysis_state(
            coordinator.db_path,
            "running",
            label=label,
            done=done,
            total=total,
            current=getattr(coordinator, "current_path", ""),
        )
        self._report_analysis_ui(coordinator, label, done, total)

    def _on_analysis_done(self, count):
        window = self.parent()
        coordinator = self.sender()
        if (
            not window._closing
            and self._live(coordinator)
            and not coordinator.draining
            and coordinator.db_path == window.db.path
            and not coordinator._stop
            and coordinator.db_path not in self._scan_queue
            and count
        ):
            window.space.changed(finished=True)
            failed = coordinator.failures.total()
            message = (tr("Background analysis · {0:,} succeeded, {1:,} failed", count - failed, failed)
                       if failed else tr("Background analysis complete — {0} file(s)", count))
            window.statusBar().showMessage(message, 8000 if failed else 3000)

    def _on_analysis_failed(self, error):
        window = self.parent()
        coordinator = self.sender()
        if not window._closing and coordinator is self.analysis and coordinator.db_path == window.db.path:
            window.statusBar().showMessage(tr("Background analysis stopped — {0}", error), 15000)

    def _release(self, job):
        path = job.request.path
        self._active.pop(path)
        if isinstance(job, Scanner) and path in self._folder_adds:
            _, waiting = self._scan_keys(path)
            self._folder_adds[path] = {k: p for k, p in self._folder_adds[path].items() if k in waiting}
            if not self._folder_adds[path]:
                self._folder_adds.pop(path)
            if path == self.parent().db.path:
                self.sync_folder_status()
        self._disks.pop(job.request, None)
        if job is not self.scanner:
            job.deleteLater()
        self._sync_task()

    def _job_finished(self):
        window = self.parent()
        job = self.sender()
        path = job.request.path
        if window._closing or self._active.get(path) is not job:
            return
        window.task.finish(job)
        self._release(job)
        if job._manual_stop:
            self._remove_queued_path(path)
            self._paused_libraries.add(path)
            if isinstance(job, AnalysisCoordinator) and path == window.db.path:
                window.feedback.showMessage(tr("Background analysis stopped"))
        if isinstance(job, Scanner) and job.disk_order and not job._stop:
            self._disk_order[path] = job.disk_order
        if path in self._scan_queue:
            self._set_analysis_state(path, "queued", label=tr("Scan · waiting in queue"))
        elif path in self._analysis_queue:
            self._set_analysis_state(path, "queued", label=tr("Background analysis · waiting in queue"))
        elif not job._stop and getattr(job, "summary", {}).get("completed", True) and self._has_pending_analysis(path):
            self._queue_analysis_path(path, front=path == window.db.path)
        else:
            self._disk_order.pop(path, None)
            self._clear_analysis_state(path)
        self._dispatch()

    def update_pauses(self, playing=None):
        window = self.parent()
        if window._closing:
            return
        is_playing = window.player.playing if playing is None else bool(playing)
        if is_playing:
            self.waveform_io_pause.set()
        else:
            self.waveform_io_pause.clear()
        foreground = any(worker.isRunning() and is_network_path(worker._fp) for worker in window._wf_workers)
        if is_playing or window._preview.pending or foreground:
            self.analysis_io_pause.set()
        else:
            self.analysis_io_pause.clear()

    def queue_row(self, path):
        window = self.parent()
        if window._closing:
            return
        sender = self.sender()
        if isinstance(sender, AnalysisCoordinator) and (
            not self._live(sender) or sender.db_path != window.db.path
        ):
            return
        self._analysis_changed_paths.add(os.path.normpath(path))
        if not self._analysis_refresh_timer.isActive():
            self._analysis_refresh_timer.start()

    def flush_analysis(self):
        window = self.parent()
        self._analysis_refresh_timer.stop()
        if window._closing or not self._analysis_changed_paths:
            return
        paths = self._analysis_changed_paths
        self._analysis_changed_paths = set()
        window._search.refresh_paths(paths)
        if window.infoPanel.path in paths:
            window._show_file_info(window.infoPanel.path)

    def _yield_to_input(self):
        # Include other disks: their decoders and cache callbacks share the GUI's CPU.
        for job in self._active.values():
            if isinstance(job, AnalysisCoordinator):
                job.yield_to_input()

    def _prioritize_visible(self, batches):
        for path in batches:
            job = self._active.get(path)
            if isinstance(job, AnalysisCoordinator) and not job._stop:
                job.prioritize(self.priority_paths())

    def priority_paths(self, current=None):
        window = self.parent()
        rows = window.tbl._file_model.rows
        indices = []
        current_row = window.tbl.currentRow()
        if 0 <= current_row < len(rows):
            indices.append(current_row)
        for distance in range(1, 6):
            indices.extend((current_row + distance, current_row - distance))
        first = window.tbl.rowAt(0)
        last = window.tbl.rowAt(max(0, window.tbl.viewport().height() - 1))
        if first < 0:
            first = 0
        if last < 0:
            last = min(len(rows) - 1, first + 50)
        indices.extend(range(first, last + 1))
        paths = []
        if current:
            paths.append(os.path.normpath(current))
        for index in indices:
            if not 0 <= index < len(rows):
                continue
            try:
                path = os.path.normpath(rows[index]["path"])
            except (KeyError, TypeError):
                continue
            if path not in paths:
                paths.append(path)
        return paths
