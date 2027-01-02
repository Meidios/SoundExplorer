"""Use the existing waveform selection as the single source for Take audition and capture."""
from bisect import bisect_right

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtWidgets import QInputDialog, QMenu

from soundexplorer_core.events import DetectedRegions, RegionSettings, Take, TakeSettings

from .chrome import menu_section
from .i18n import tr
from .icons import menu_icon


class TakeBrowser:
    def __init__(self, w):
        self.w = w
        self.transport = w.regions
        self.transport.takes = self
        self.filter = None
        self._before_search = False
        self._selecting = False
        self.revision = 0
        self.notice = ""
        self.pending_timer = QTimer(w, singleShot=True, interval=400)
        self.pending_timer.timeout.connect(self.play_pending)
        self._old_loop = w.bLoop.isChecked()
        self.reset()
        w.bFullFile.clicked.connect(self.full_file)
        w.bTake.toggled.connect(self.toggle)
        w.bTakeMenu.clicked.connect(self.menu)
        w.bLoopMaker.clicked.connect(self.open_loop)
        w.wav.setContextMenuPolicy(Qt.CustomContextMenu)
        w.wav.customContextMenuRequested.connect(self.edit_menu)
        w.wav.takeClicked.connect(self.select)
        w.bLoop.toggled.connect(self.loop_changed)

    @property
    def enabled(self):
        return self.w.bTake.isChecked()

    @property
    def detect(self):
        return self.enabled or self.w._settings.get("enable_region_detection", True)

    @property
    def automatic(self):
        return self.enabled and self._auto is not None and self._auto == self.w.wav.timeline.selection

    def reset(self):
        self.revision += 1
        self.clear_notice()
        self.pending_timer.stop()
        self.previewing_file = False
        self.edits = []
        self.original = None
        self.all = None
        self.events = []
        self.bounds = []
        self._auto = None
        self.waiting = False
        self.random_pending = False
        self.w.wav.take_ranges = []
        self.w.wav.sync_frame = None
        self.w.bLoopMaker.setEnabled(False)
        self.transport.index = 0
        self.refresh_label()

    def close(self):
        self.pending_timer.stop()

    def clear_notice(self):
        if self.notice and self.w.statusBar().currentMessage() == self.notice:
            self.w.statusBar().clearMessage()
        self.notice = ""

    def refresh_label(self):
        n = len(self.events)
        current = self.transport.index + 1 if self.automatic else 0
        title = tr("Take")
        hint = ""
        if self.enabled:
            if self.all is None and self.w.player.ok:
                title += " …"
                hint = tr("Detecting takes…")
            elif self.all is not None and not n:
                hint = tr("No matching takes") if self.filter else tr("No takes · Full file · Settings > Region")
                title = tr("Take · 0")
            elif self.all is not None:
                title += f" {current}/{n}" if current else f" · {n}"
        if self.enabled and self.w.wav.timeline.selection and not current:
            hint = tr("Manual selection")
        self.w.wav.current_take_index = current - 1
        compact = self.w.transport.width() < 540
        text = title.removeprefix(tr("Take ")) if compact and n else title
        self.w.bFullFile.setChecked(self.w.wav.whole_file and not self.w.wav.timeline.selection)
        self.w.bTake.setText(text)
        self.w.bTake.setAccessibleName(title)
        suffix = tr(" · Matching takes") if self.filter else ""
        self.w.bTake.setToolTip(title + suffix + "\n" + (hint + "\n" if hint else "") +
                                tr("Click a take or use Left / Right · Shift+drag to select · Right-click to edit"))

    def set_filter(self, value):
        if value == self.filter:
            return
        if self.filter is None:
            self._before_search = self.enabled
        self.filter = value
        if value and self.edits:
            self.edits.clear()
            self.set_events(self.original)
        self.transport.index = 0
        enabled = self._before_search if value is None else True
        if enabled != self.enabled:
            self.w.bTake.setChecked(enabled)
        elif enabled:
            self.rebuild()

    def full_file(self):
        """Switch the transport and the drag range without changing detection or edits."""
        w = self.w
        if not w.player.ok or not w.wav.isEnabled() or w._preview.pending:
            self.refresh_label()
            return
        playing = w.player.playing
        self.pending_timer.stop()
        self.waiting = self.random_pending = self.previewing_file = False
        w._stop()
        self._old_loop = w.bLoop.isChecked()
        w.wav.whole_file = True
        w.bTake.setChecked(False)
        w._audition.end_clip_edit()
        w.wav.clear_selection()
        w.wav.fit_all()
        w.player.seek_frame(0)
        w._on_tick(0)
        self.refresh_label()
        if playing:
            w._play_from(0)

    def toggle(self, enabled):
        w = self.w
        if enabled:
            w.wav.whole_file = False
            self._old_loop = w.bLoop.isChecked()
        else:
            self.clear_notice()
            self.pending_timer.stop()
            self.waiting = self.random_pending = False
            w.bLoop.setChecked(self._old_loop)
            if w.randomizer.target == "take":
                w.randomizer.choose("file", play=False)
        self.rebuild()
        if enabled and self.all is None and w.player.ok and not w._preview.pending:
            # Includes upgrades from a ratio-only preview and explicit use with detection off.
            w._start_wf_analysis(w._loaded_fp)

    def install(self, events):
        # A late preview must not replace a hand-drawn range or a recalled Clip.
        if events is None:
            return
        data = [e if isinstance(e, Take) else Take(*e) for e in events]
        self.original = data
        if self.edits:
            return
        if self.all == data and self.w.wav.auto_regions:
            return
        self.set_events(data)

    def set_events(self, data):
        self.pending_timer.stop()
        self.clear_notice()
        self.all = data
        if self.w.player.ok and self.w.wav.isEnabled():
            self.w._sync_wave_tools()
        self.rebuild()

    def rebuild(self):
        w = self.w
        wave = w.wav
        selected = self._auto is not None and self._auto == wave.timeline.selection
        playing = selected and w.player.playing
        if selected:
            if playing:
                w._stop()
            wave.clear_selection()
        self._auto = None
        self.events = (self.all if self.enabled else self.original) or []
        self.revision += 1
        if self.enabled and self.filter:
            self.events = [t for t in self.events if self.filter.accepts(t.start, t.end, w.player.sr)]
        if self.all is not None or not self.enabled:
            visible = self.events if self.detect else []
            wave.set_analysis(regions=DetectedRegions(visible, w.player.frames))
        self.bounds = self._playback_bounds() if self.enabled else []
        wave.take_ranges = [(lo, hi) for lo, hi, _ in self.bounds]
        if self.previewing_file and not w.player.playing:
            self.previewing_file = False
        if (self.enabled and self.all is not None and wave.isEnabled()
                and (not wave.timeline.selection or self.random_pending)):
            if self.events:
                if self.random_pending:
                    self.random_pending = False
                    w.randomizer.random_take()
                elif self.previewing_file:
                    self._join_autoplay()
                else:
                    self.select(min(self.transport.index, len(self.events) - 1), play=playing or self.waiting)
            elif self.waiting and not self.filter and not self.random_pending:
                w._play_from(0)
            elif self.waiting or self.random_pending:
                self.no_takes()
            self.waiting = self.random_pending = False
        self.refresh_label()

    def _playback_bounds(self):
        trim = TakeSettings.from_config(self.w._settings)
        player = self.w.player
        manual = set()
        if self.edits:
            original = set(self.original or ())
            manual = {i for i, event in enumerate(self.events) if event not in original}
        bounds = []
        for i, event in enumerate(self.events):
            # A manual cut fixes both edges and limits the neighboring handles.
            if i in manual:
                lower, upper = event.start, event.end
            else:
                lower = self.events[i - 1].end if i - 1 in manual else 0
                upper = self.events[i + 1].start if i + 1 in manual else player.frames
            bounds.append(trim.bounds(event, player.sr, lower, upper))
        return bounds

    def _join_autoplay(self):
        # Detection missed the preview deadline. Changing the live range keeps
        # the playhead inside a take, or skips a gap to the next take's start.
        if not self.w._preview.autoplay or not self.continuous:
            return
        frame = self.w.player.current_frame
        for index, (_, end, _) in enumerate(self.bounds):
            if frame < end:
                self.select(index, play=False)
                self.follow_sequence()
                break

    def no_takes(self):
        self.notice = (tr("No matching takes. Check the take filter.") if self.filter
                       else tr("No takes detected. Adjust detection or try Foley."))
        self.w.statusBar().showMessage(self.notice, 4000)

    def play_pending(self):
        if (self.waiting and self.enabled and self.all is None and not self.filter and not self.random_pending
                and self.w.player.ok and self.w.wav.isEnabled() and not self.w.wav.timeline.selection):
            self.waiting = False
            self.previewing_file = True
            self.w._play_from(0)

    def selection_changed(self):
        if self._selecting:
            return
        self._auto = None
        self.previewing_file = False
        self.waiting = self.random_pending = False
        wave = self.w.wav
        selection = wave.timeline.selection
        if not selection or wave.sync_frame is None or not selection[0] <= wave.sync_frame < selection[1]:
            wave.sync_frame = None
        self.refresh_label()

    def select(self, index, *, play=True):
        w = self.w
        if not self.enabled or not w.wav.isEnabled() or not 0 <= index < len(self.bounds):
            return
        self.waiting = self.random_pending = False
        self.transport.index = index
        self.previewing_file = False
        lo, hi, anchor = self.bounds[index]
        self._auto = (lo, hi)
        self._selecting = True
        try:
            w.wav.sync_frame = anchor
            w.wav.select_frames(lo, hi)
        finally:
            self._selecting = False
        view = w.wav.timeline
        if lo >= view.end or hi <= view.start:
            view.view(lo - view.span // 8, view.span)
            w.wav._view_changed()
        self.refresh_label()
        if play:
            w._play_from(lo)

    def start(self):
        if self.w.wav.timeline.selection:
            return False
        if self.all is None:
            self.waiting = True
            if not self.filter:
                self.pending_timer.start()
        elif self.events:
            self.select(min(self.transport.index, len(self.events) - 1))
        elif self.filter:
            self.no_takes()
        else:
            self.w._play_from(0)
        return True

    def step(self, delta):
        if not self.events:
            self.no_takes()
            return
        if self.automatic:
            index = self.transport.index + delta
        else:
            selection = self.w.wav.timeline.selection
            at = selection[0] if selection else self.w.player.current_frame
            order = range(len(self.events)) if delta > 0 else reversed(range(len(self.events)))
            index = next((i for i in order if (self.events[i].start - at) * delta > 0), self.transport.index)
        self.select(index)

    def loop_changed(self, checked):
        if self.enabled and checked:
            self.transport.cancel()
        elif self.enabled and self.w.player.playing:
            self.follow_sequence()

    @property
    def continuous(self):
        return not self.w.bLoop.isChecked() and self.w._settings.get("take_continuous", True)

    def playback(self, mode):
        if not self.enabled:
            self.w.bTake.setChecked(True)
        if mode != "loop":
            self.w._settings["take_continuous"] = mode == "continuous"
        self.w.bLoop.setChecked(mode == "loop")
        self.transport.cancel()
        if self.w.player.playing:
            self.follow_sequence()

    def follow_sequence(self):
        if self.automatic and self.continuous:
            self.transport.follow()

    def detection_changed(self):
        w = self.w
        if self.automatic:
            w._stop()
            w.wav.clear_selection()
        anchor = w.wav.sync_frame
        self.reset()
        w.wav.sync_frame = anchor
        w._sync_wave_tools()
        if self.filter:
            w._refresh()

    def cache_request(self):
        if self.filter and self.enabled:
            return self.w._wave_store.take_cache, RegionSettings.from_config(self.w._settings)
        return None

    def open_loop(self):
        from .loop_maker import open_loop_maker

        open_loop_maker(self.w)

    def edit_menu(self, pos):
        w = self.w
        if not self.enabled or self.filter or not w.wav.isEnabled() or not w.player.ok:
            return
        frame = w.wav.timeline.frame(pos.x(), w.wav.width())
        i = next((j for j, ev in enumerate(self.events) if ev.start <= frame < ev.end), -1)
        selection = w.wav.timeline.selection
        menu = QMenu(w.wav)
        menu_section(menu, tr("Take"))
        split = menu.addAction(
            menu_icon("split" if i >= 0 else "plus"),
            tr("Split take {0} here", i + 1) if i >= 0 else tr("Start new take here"),
        )
        split.setEnabled(frame > self.events[i].start if i >= 0 else self.all is not None and frame < w.player.frames)
        merge = menu.addAction(menu_icon("merge"), tr("Merge with next take"))
        merge.setEnabled(0 <= i < len(self.events) - 1)
        trim = menu.addAction(menu_icon("fit_range"), tr("Use selection as take boundaries"))
        trim.setEnabled(i >= 0 and bool(selection) and not self.automatic)
        undo = menu.addAction(menu_icon("undo"), tr("Undo take edit"))
        undo.setEnabled(bool(self.edits))
        menu_section(menu, tr("Settings"))
        settings = menu.addAction(menu_icon("settings"), tr("Region settings…"))
        revision = self.revision
        chosen = menu.exec(w.wav.mapToGlobal(pos))
        menu.deleteLater()
        if revision != self.revision:
            return
        if chosen == settings:
            w._open_settings(page="Region")
        elif chosen in (split, merge, trim, undo):
            actions = {split: "split" if i >= 0 else "new", merge: "merge", trim: "trim", undo: "undo"}
            self.edit_take(actions[chosen], i, frame)

    def edit_take(self, action, index, frame):
        if not self.enabled or self.filter:
            return
        updated = self.events.copy()
        if action == "undo":
            if self.edits:
                previous, index = self.edits.pop()
                self.transport.index = index
                self.set_events(previous)
                self.w.wav.take_edit(updated, previous)
            return
        item = updated[index] if 0 <= index < len(updated) else None

        def part(lo, hi):
            return Take(lo, hi, *(p if lo <= p < hi else lo for p in item[2:]))

        if action == "new":
            index = bisect_right(updated, frame, key=lambda event: event.end)
            end = updated[index].start if index < len(updated) else self.w.player.frames
            if self.all is None or not 0 <= frame < end:
                return
            updated.insert(index, Take(frame, end, frame, frame, frame))
            self.previewing_file = False
            if not self.automatic and self.w.wav.timeline.selection:
                self.w.wav.clear_selection()
        elif item is None:
            return
        elif action == "split" and item.start < frame < item.end:
            updated[index:index + 1] = [part(item.start, frame), part(frame, item.end)]
        elif action == "merge" and index + 1 < len(updated):
            updated[index:index + 2] = [part(item.start, updated[index + 1].end)]
        elif action == "trim" and self.w.wav.timeline.selection and not self.automatic:
            lo, hi = self.w.wav.timeline.selection
            if (index and lo < updated[index - 1].end or
                    index + 1 < len(updated) and hi > updated[index + 1].start):
                self.w.statusBar().showMessage(tr("Selection overlaps another take. Merge the takes first."))
                return
            updated[index] = part(lo, hi)
            self.w.wav.clear_selection()
        else:
            return
        before = self.events
        self.edits = self.edits[-19:] + [(before, self.transport.index)]
        self.transport.index = index
        self.set_events(updated)
        self.w.wav.take_edit(before, updated)

    def menu(self):
        w = self.w
        menu = QMenu(w.bTakeMenu)
        whole = menu.addAction(menu_icon("audio_file"), tr("Full file"))
        whole.setEnabled(w.player.ok and w.wav.isEnabled())
        whole.setCheckable(True)
        whole.setChecked(w.bFullFile.isChecked())
        menu.addSeparator()
        current = "loop" if w.bLoop.isChecked() else "continuous" if self.continuous else "once"
        for title, key in ((tr("Play one take"), "once"), (tr("Loop current take"), "loop"),
                           (tr("Play takes in sequence"), "continuous")):
            action = menu.addAction(title, lambda checked=False, mode=key: self.playback(mode))
            action.setCheckable(True)
            action.setChecked(key == current and not w.wav.whole_file)
        menu.addSeparator()
        manual = menu.addAction(tr("Set sync frame…"))
        manual.setEnabled(bool(w.wav.isEnabled() and w.wav.timeline.selection))
        maker = menu.addAction(tr("Loop Maker…"))
        maker.setEnabled(bool(w.wav.isEnabled() and w._audition.current_take()))
        settings = menu.addAction(tr("Region settings…"))
        chosen = menu.exec(w.bTakeMenu.mapToGlobal(QPoint(0, w.bTakeMenu.height())))
        menu.deleteLater()
        if chosen == whole:
            self.full_file()
        elif chosen == maker:
            self.open_loop()
        elif chosen == settings:
            w._open_settings(page="Region")
        elif chosen == manual and w.wav.timeline.selection:
            lo, hi = w.wav.timeline.selection
            value, ok = QInputDialog.getDouble(w, tr("Sync point"), tr("Source frame"), w.wav.sync_frame or lo, lo, hi - 1, 0)
            if ok:
                w.wav.sync_frame = int(value)
                w.wav.update()
