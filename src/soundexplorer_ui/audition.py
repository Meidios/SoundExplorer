"""Keep selection intent, Inspector data and delayed waveform requests together."""

import math
import os
import sqlite3
from dataclasses import asdict, replace

from PySide6.QtCore import QObject, QSignalBlocker, QTimer

from soundexplorer_core.analysis import (
    ANALYSIS_VERSION,
    DETAIL_WAVEFORM_BINS,
    LIST_WAVEFORM_BINS,
    MAIN_FAST_WAVEFORM_BINS,
    waveform_envelope,
)
from soundexplorer_core.loops import Program
from soundexplorer_core.storage import normalize_path
from soundexplorer_services.file_tasks import metadata_row
from soundexplorer_services.preview import PreviewController
from soundexplorer_ui.results import TableSelection, format_channels
from soundexplorer_ui.timeline import timecode

from .i18n import tr


class AuditionSession(QObject):
    def __init__(self, window, store):
        super().__init__(window)
        self.controller = PreviewController(self, store.analysis, store.waveforms)
        self.controller.ready.connect(self.ready)
        self.controller.artwork.connect(self.artwork)
        self.controller.failed.connect(self.failed)
        self.prepared = None
        self.take = None
        self._take_active = False
        self._pending_segment = None
        self._loop = None
        self.editing_clip = None
        self._spot_ratio = None
        self._restoring_preview = False
        self._loaded_source = None
        self._error = ""
        self._sweep = False
        window.wav.retry.clicked.connect(self.retry)
        window.wav.drag_take = self.drag_take
        self._artwork = None
        self._inspector = QTimer(self, singleShot=True, interval=95)
        self._inspector.timeout.connect(self._show_inspector)
        self._fast = QTimer(self, singleShot=True, interval=35)
        self._fast.timeout.connect(self._launch_fast)
        self._detail = QTimer(self, singleShot=True)
        self._detail.timeout.connect(self._launch_detail)

    def schedule_fast(self, path, request_id):
        self._fast_args = (os.path.normpath(path), request_id)
        self._fast.start(125 if self._sweep else 35)

    def schedule_detail(self, delay, path, bins, request_id, need_waveform):
        self._detail_args = (os.path.normpath(path), bins, request_id, need_waveform)
        self._detail.start(delay)

    def _launch_fast(self):
        self.parent()._launch_fast_waveform(*self._fast_args)

    def _launch_detail(self):
        self.parent()._launch_wf_analysis(*self._detail_args)

    def _stop_timers(self):
        window = self.parent()
        self._fast.stop()
        self._detail.stop()
        window._prefetch_timer.stop()
        window._prefetch_restart = False
        window._wf_request_id += 1
        window._fast_wf_request_id += 1

    def cancel_waveforms(self):
        window = self.parent()
        self._stop_timers()
        for worker in (*window._wf_workers, *window._fast_wf_workers, window._prefetch_worker):
            if worker is not None:
                worker.cancel()

    def pause_for_shutdown(self):
        self._inspector.stop()
        self._stop_timers()
        self.controller.invalidate()

    def close(self, shutdown):
        # WorkspaceLifecycle cancels all running jobs together.
        self.parent().takes.close()
        self._inspector.stop()
        self._stop_timers()
        self.controller.close(shutdown)

    def retry(self):
        self.request(True, 0)

    def _unload(self):
        window = self.parent()
        self._loop = None
        window.randomizer.unload()
        self.end_clip_edit()
        window.player.unload()
        window.eq.graph.clear()
        window.takes.reset()
        if self._take_active:
            from .listening import set_flag

            self._take_active = False
            window.player.clip_gain = 1.0
            window.player.speed = 1.0
            set_flag(window, "reverse", False)

    def reset(self, count=0, message=None, *, preserve=False):
        window = self.parent()
        had_preview = window._loaded_fp or self.controller.pending or self._error or message
        self._inspector.stop()
        self.controller.invalidate()
        window._work.update_pauses()
        self._sweep = False
        self.prepared = self._artwork = self._spot_ratio = None
        self.take = None
        self._pending_segment = None
        if self._error and window.feedback.currentMessage() == self._error:
            window.feedback.clearMessage()
        self._error = ""
        window.wav.retry.hide()
        window.wav.setEnabled(not preserve)
        if preserve:
            if window.wav.transfer_job:
                window.wav.transfer_job.cancel()
            return
        window.infoPanel._empty(message or (tr("{0:,} files selected", count) if count else tr("No file selected")))
        if not had_preview:
            return
        if window._loaded_fp:
            window.regions.cancel()
            self.cancel_waveforms()
            window._loaded_fp = ""
            self._unload()
            window.wav.clear()
            window.zoomSld.set_zoom_factor(1)
            window.bPlay.set_command("play", tr("Play"), tr("Play (Space)"))
        window._slider_held = False
        window.sld.setValue(0)
        window.lInfo.setText("")
        window.lDur.setText("00:00.000")
        window.lPos.setText("00:00.000")

    def request(self, auto_play, info_delay, *, restoring=False, sweep=False):
        window = self.parent()
        if self.controller.closed:
            return
        count = window.tbl.selection_count()
        if count != 1:
            self.reset(count)
            return
        path = os.path.normpath(window.tbl.get_selected_paths()[0])
        row = window.tbl.currentRow()
        model = window.tbl.model()
        segment = None
        database = None
        if 0 <= row < len(model.rows):
            candidate = model.rows[row]
            if (
                os.path.normpath(str(candidate.get("path", ""))) == path
                and candidate.get("start_frame") is not None
                and candidate.get("end_frame") is not None
            ):
                segment = (int(candidate["start_frame"]), int(candidate["end_frame"]), candidate.get("anchor_frame"))
                database = model.source_for_row(candidate)
            elif os.path.normpath(str(candidate.get("path", ""))) == path:
                database = model.source_for_row(candidate)
        if database is None:
            database = model.source_for(path)
        self._restoring_preview = restoring and window.player.ok and path == window._loaded_fp
        self.reset(preserve=True)
        self._pending_segment = segment
        self._sweep = sweep
        if sweep and window.infoPanel.path:
            window.infoPanel._empty(tr("Previewing…"))
        if not self._restoring_preview:
            window.regions.cancel()
            self.cancel_waveforms()
            self._unload()
            window.wav.set_playing(False)
            window._slider_held = False
            window.bPlay.set_command("play", tr("Play"), tr("Play (Space)"))
        if window._analysis_coordinator and window._analysis_coordinator.isRunning():
            window._analysis_coordinator.prioritize(window._work.priority_paths(path))
        self.controller.request(
            path,
            database or window.db.path,
            window._analysis_settings_signature(),
            window._analysis_cache.get(path, {}),
            auto_play,
            info_delay,
            immediate=sweep,
            take_cache=window.takes.cache_request(),
        )
        window._work.update_pauses()

    def current_take(self):
        w = self.parent()
        if not w._loaded_fp or self.controller.pending or not w.player.ok:
            return None
        lo, hi = w.wav.timeline.selection or (0, w.player.frames)
        anchor = w.wav.sync_frame
        if anchor is None or not lo <= anchor < hi:
            anchor = lo
        model = w.tbl.model()
        row = w.tbl.currentRow()
        current_row = None
        if 0 <= row < len(model.rows):
            candidate = model.rows[row]
            if os.path.normpath(str(candidate.get("path", ""))) == os.path.normpath(w._loaded_fp):
                current_row = candidate
        database = model.source_for_row(current_row) if current_row is not None else model.source_for(w._loaded_fp)
        take = dict(path=w._loaded_fp, start=lo, end=hi, anchor=anchor, rate=w.player.sr,
                    database=database or w.db.path,
                    channels=w.player._ch, frames=w.player.frames, speed=w.player.speed,
                    reverse=w.player.options.reverse, gain=round(20 * math.log10(w.player.clip_gain), 10),
                    processing=asdict(w.player.processing))
        if current_row is not None and current_row.get("segment_id"):
            take["segment_id"] = current_row["segment_id"]
        if self._loop and w.player._program:
            take["loop"] = self._loop
        return take

    def drag_take(self):
        w = self.parent()
        if w.takes.enabled or w.randomizer.base is not None or self._take_active:
            take = self.current_take()
            if take and (take.get("loop") or take["speed"] != 1 or take["reverse"] or take["gain"]):
                return take
        return None

    def play_take(self, take, *, autoplay=True):
        self.play_source(take["path"], take.get("database"), take=take, autoplay=autoplay)

    def end_clip_edit(self):
        self.editing_clip = None
        self.parent().bUpdateClip.hide()

    def update_clip(self):
        w = self.parent()
        original = self.editing_clip
        current = self.current_take()
        if not original or not current or normalize_path(original["path"]) != normalize_path(current["path"]):
            return
        start, end = current["start"], current["end"]
        if original.get("loop") and not current.get("loop"):
            w.statusBar().showMessage(tr("Edit the bounds in Loop Maker or add this range as a new clip."), 5000)
            return
        try:
            self.editing_clip = w.studio.update_clip(
                original, start=start, end=end, anchor=current["anchor"], gain=current["gain"], speed=current["speed"],
                reverse=current["reverse"], processing=current["processing"],
            )
        except (ValueError, sqlite3.Error) as exc:
            w.statusBar().showMessage(str(exc), 5000)
            return
        w.clips.sync()
        w.statusBar().showMessage(tr("Updated {0}", self.editing_clip['label']), 2500)

    def play_source(self, path, database, *, take=None, autoplay=True):
        w = self.parent()
        segment_key = take.get("segment_id") if take else None
        w.tbl.restore_selection(
            TableSelection(
                (path,), path, keys=(segment_key,) if segment_key else (), current_key=segment_key,
            )
        )
        self.reset(preserve=True)
        w.regions.cancel()
        self._unload()
        self.cancel_waveforms()
        self._restoring_preview = False
        self.take = take
        model = w.tbl.model()
        database = model.source_for_key(segment_key) or model.source_for(path) or database or w.db.path
        self.controller.request(path, database, w._analysis_settings_signature(),
                                w._analysis_cache.get(path, {}), autoplay, 0)
        w._work.update_pauses()

    def restore_take(self, take):
        w = self.parent()
        if take.get("loop"):
            program = Program.from_clip(take)
            if self._loaded_source and program.source != self._loaded_source:
                self.controller.autoplay = False
                w.statusBar().showMessage(tr("Loop source changed. Review the recording before playback."), 6000)
                return
        if (w.player.sr, w.player.frames, w.player._ch) != (take["rate"], take["frames"], take["channels"]):
            self.controller.autoplay = False
            w.statusBar().showMessage(tr("Recording changed. Verify clip boundaries before playback."), 6000)
            return
        w.eq.restore_processing(take["processing"])
        with QSignalBlocker(w.spdSld):
            w.spdSld.setValue(round(take["speed"] * 100))
        w.player.speed = take["speed"]
        w.spdLabel.setText(f"{w.player.speed * 100:g}%")
        w.player.configure_monitor(replace(w.player.options, reverse=take["reverse"]))
        w.player.clip_gain = 10 ** (take["gain"] / 20)
        self._take_active = True
        w.wav.select_frames(take["start"], take["end"])
        if take.get("loop"):
            self._loop = take["loop"]
            w.player.set_program(program)
        w.wav.sync_frame = take["anchor"] if take["anchor"] != take["start"] else None
        if "id" in take:
            self.editing_clip = dict(take)
            w.bUpdateClip.setToolTip(tr("Update Clip · {0}", take['label']))
            w.bUpdateClip.show()

    def ready(self, generation, preview):
        window = self.parent()
        if self.controller.closed or generation != self.controller.generation:
            return
        self.controller.pending = False
        # Refilling a filtered table must not reset the playhead or waveform selection.
        if self._restoring_preview and self._loaded_source != preview.source:
            self._unload()
            self._restoring_preview = False
        if not self._restoring_preview and not window._load(preview):
            self.failed(generation, tr("Cannot load this file. Check the source and audio output."))
            return
        window.wav.setEnabled(True)
        self.prepared = preview
        if self.take:
            self.restore_take(self.take)
            self.take = None
        elif self._pending_segment:
            start, end, anchor = self._pending_segment
            if 0 <= start < end <= window.player.frames:
                window.wav.select_frames(start, end)
                if anchor is not None and start <= anchor < end:
                    window.wav.sync_frame = anchor if anchor != start else None
        self._pending_segment = None
        if not self._restoring_preview or window.takes.all is None:
            window.takes.install(window._analysis_cache.get(window._loaded_fp, {}).get("takes"))
        elif window.takes.enabled and not window.wav.timeline.selection and window.takes.events:
            window.takes.rebuild()
        window.takes.refresh_label()
        window._sync_wave_tools()
        from .listening import sync_transport
        sync_transport(window)
        window.randomizer.refresh()
        if self.controller.autoplay:
            if self._spot_ratio is None:
                window.regions.start()
            else:
                window.wav.clear_selection()
                window._spot(self._spot_ratio)
        self._spot_ratio = None
        window._work.update_pauses()
        # Keep metadata layout and cover work off the sweep's playback path.
        if self._sweep:
            self._inspector.start()
        else:
            self._show_inspector()

    def _show_inspector(self):
        if self.prepared is not None and not self.controller.closed:
            self.parent().infoPanel.show_file(self.prepared, self._artwork)

    def audition_at(self, path, ratio):
        window = self.parent()
        if window.tbl.get_selected_paths() != [path]:
            return
        if not self._take_active and not self.controller.pending and window.player.ok and window._loaded_fp == path:
            window.wav.clear_selection()
            window._spot(ratio)
        else:
            self.request(True, 0)
            self._spot_ratio = ratio

    def artwork(self, generation, artwork):
        window = self.parent()
        if self.controller.closed or generation != self.controller.generation or self.prepared is None:
            return
        self._artwork = artwork
        if not self._inspector.isActive():
            window.infoPanel.set_artwork(artwork)

    def failed(self, generation, message):
        window = self.parent()
        if self.controller.closed or generation != self.controller.generation:
            return
        self.reset(message=tr("Cannot preview this file"))
        paths = window.tbl.get_selected_paths()
        if len(paths) == 1:
            window.lInfo.setText(tr("Preview failed  ·  ") + os.path.basename(paths[0]))
            window.wav.retry.setToolTip(message)
            window.wav.retry.show()
        self._error = message
        window.statusBar().showMessage(message, 8000)

    def refresh_details(self, fp):
        window = self.parent()
        if self.prepared and self.prepared.path == os.path.normpath(fp):
            model = window.tbl.model()
            row = window.tbl.currentRow()
            database = None
            if 0 <= row < len(model.rows):
                candidate = model.rows[row]
                if os.path.normpath(str(candidate.get("path", ""))) == os.path.normpath(fp):
                    database = model.source_for_row(candidate)
            self.prepared.row = (
                metadata_row(window.db, fp, {fp: database or model.source_for(fp)}) or self.prepared.row
            )
            window.infoPanel.show_file(self.prepared, self._artwork)

    def load(self, preview):
        window = self.parent()
        fp = preview.path
        window.regions.cancel()
        self.cancel_waveforms()
        head = window._audio_cache.get(fp, source=preview.source)
        # Only immediate autoplay can use this preview's file check. A manual
        # start can be minutes later, after a DAW has overwritten the source.
        if not window.player.load(fp, cached_data=head if self.controller.autoplay else None, file_info=preview.info):
            self._unload()
            window._on_stopped()
            return False
        window._loaded_fp = key = fp
        self._loaded_source = preview.source
        if (
            not preview.stale_index and preview.row and "analysis_version" in preview.row.keys()
            and preview.row["analysis_version"] == ANALYSIS_VERSION and preview.row["analysis_state"] == "ready"
        ):
            window.player.levels = (preview.row["integrated_lufs"], preview.row["true_peak"])
        window.eq.load(fp, window.player.sr, window.player._ch)
        ac = window._analysis_cache.install(key, preview.source, preview.analysis)
        cached_waveform = ac.get("waveform")
        cached_fast = ac.get("fast_waveform")
        if preview.migrate:
            window._queue_waveform_cache_save(key, "detail", cached_waveform, source=preview.source)
        if preview.migrate:
            window._save_analysis_cache(key)
        peaks = preview.peaks
        if not peaks and head is not None:
            peaks = waveform_envelope(head[0], LIST_WAVEFORM_BINS)
        colors = ac.get("colors")
        regions = ac.get("regions") if window.takes.detect else None
        initial_waveform = cached_waveform if window._waveform_bin_count(cached_waveform) > 0 else cached_fast
        if window._waveform_bin_count(initial_waveform) == 0:
            initial_waveform = peaks
        window.wav.load_summary(
            initial_waveform,
            window.player.sr,
            window.player.dur,
            fp,
            colors=colors,
            regions=regions,
            frames=window.player.frames,
        )
        fast_expected = min(MAIN_FAST_WAVEFORM_BINS, window.player.frames)
        if window._active_tab and window._active_tab.candidates:
            window.wav.candidates = window._active_tab.candidates[2].get(normalize_path(fp), ())
        expected = min(DETAIL_WAVEFORM_BINS, window.player.frames)
        if window.wav.n_bins < fast_expected:
            window._start_fast_waveform(fp)
        missing_waveform = window._needs_waveform(expected)
        missing_colors = window._settings.get("enable_spectral_colors", True) and not colors
        missing_regions = window.takes.detect and (regions is None or window.takes.enabled and "takes" not in ac)
        if missing_waveform or missing_colors or missing_regions:
            window._start_wf_analysis(fp)
        if not self._sweep:
            window._schedule_adjacent_waveform_prefetch()
        window.lDur.setText(timecode(window.player.frames, window.player.sr))
        window.lPos.setText("00:00.000")
        window.sld.setValue(0)
        ch = format_channels(window.player._ch)
        window.lInfo.set_file(os.path.basename(fp), window.player.sr, ch)
        window.bPlay.set_command("play", tr("Play"), tr("Play (Space)"))
        window.regions.index = 0
        return True
