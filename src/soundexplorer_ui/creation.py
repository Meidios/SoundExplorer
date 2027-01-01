"""Create workspace shared by keyword search, variations and editable compound Clips."""
import random
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QMimeData, QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QDrag, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from soundexplorer_core.creation import Selection, variants
from soundexplorer_core.events import RegionSettings, TakeSettings
from soundexplorer_core.layers import audible, composition, source_key
from soundexplorer_core.monitor import Monitor
from soundexplorer_core.processing import Processing
from soundexplorer_core.source_identity import normalize_path
from soundexplorer_services import reaper_bridge
from soundexplorer_services.creation import (
    CreateSources,
    render_compounds,
    render_stems,
    search_sounds,
    selected_mix,
    thumbnails,
)
from soundexplorer_services.layer_mix import MixSource, export_layers
from soundexplorer_services.search import SearchRequest
from soundexplorer_services.transfer_files import discard_transfer

from . import motion, theme
from .batch import BatchWorker, run_job
from .chrome import button, menu_section
from .controls import ElidedLabel
from .create import _row_clip, _selected_result_clips
from .creation_controls import Parameters, line
from .creation_timeline import Arrangement
from .delivery import send_stems
from .generation_progress import GenerationDialog
from .i18n import tr
from .icons import icon, menu_icon
from .layer_options import LayerExport
from .layers import _peak, prepare_layers
from .loop_preview import PreviewSession
from .spotting import current_bin
from .studio_controls import action


@dataclass
class BatchState:
    scenes: list
    peaks: dict
    selection: Selection
    name: str
    sources: CreateSources | None
    settings: dict
    search_scope: tuple | None
    locked: frozenset[int]
    preset: int
    draft: tuple[dict, int] | None = None


def toggle_workspace(w, visible):
    w.bCreateUndo.setVisible(visible)
    w.bCreateRedo.setVisible(visible)
    if visible:
        w._stop()
        w._preview.warm_dsp()
        if w.createWorkspace is None:
            w.createWorkspace = CreateWorkspace(w)
            w.centralWidget().layout().addWidget(w.createWorkspace)
        w.createWorkspace.params.reload_libraries()
        w.createWorkspace.params.offer_selection(w.tbl.selection_count())
        controls = [w.bSidebar, w.bToggleInfo, w.bSaveLayout, *w.commandShortcuts.values(),
                    *w.titleBar.findChildren(QPushButton, "menuTrigger")]
        w.createWorkspace.suspended = [c for c in controls if c.isEnabled()]
        for control in w.createWorkspace.suspended:
            control.setEnabled(False)
    elif w.createWorkspace is not None:
        w.createWorkspace.arrangement.canvas.finish_transition()
        motion.reveal_page(w.createWorkspace, False)
        motion.reveal_page(w.createWorkspace.side, False)
        w.createWorkspace.release_audio()
        for control in w.createWorkspace.suspended:
            control.setEnabled(True)
    w.hSplit.setVisible(not visible)
    if w.createWorkspace is not None:
        w.createWorkspace.setVisible(visible)
    if visible:
        view = w.createWorkspace
        view.focus_editor()
        if view.scenes:
            motion.reveal_page(view.side)
            view.arrangement.canvas.reveal()
        else:
            motion.reveal_page(view)
    else:
        w._focus_results()
        if w.bList.isChecked():
            motion.reveal_page(w.tbl)


def _show(w, parent):
    if parent is not None and parent is not w:
        parent.hide()
    w.bCreate.setChecked(True)
    return w.createWorkspace


def original_size(w):
    view = getattr(w, "createWorkspace", None)
    if view is None:
        return 0
    scenes = view.scenes if view.params.variation else view.inactive[0].scenes
    return len(scenes[0]["layers"]) if scenes else 0


def can_import(w, count):
    return 2 <= count <= 8 or (count == 1 and 0 < original_size(w) < 8)


def import_choice(parent, current, incoming):
    if not current:
        return "replace"
    box = QMessageBox(parent)
    box.setWindowTitle(tr("Make variations"))
    box.setText(tr("Variation already has an Original group."))
    info = tr("Replace it or append {0} layers below the current {1}?", incoming, current)
    if current + incoming > 8:
        info = tr("Appending would exceed 8 layers. Replace the current group?")
    elif incoming == 1:
        info = tr("Append one layer to Original? Replacing requires at least 2 layers.")
    box.setInformativeText(info)
    replace = box.addButton(tr("Replace"), QMessageBox.DestructiveRole)
    append = box.addButton(tr("Append"), QMessageBox.AcceptRole)
    cancel = box.addButton(tr("Cancel"), QMessageBox.RejectRole)
    replace.setEnabled(incoming >= 2)
    append.setEnabled(current + incoming <= 8)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    clicked = box.clickedButton()
    box.deleteLater()
    if clicked == append and current + incoming <= 8:
        return "append"
    if clicked == replace and incoming >= 2:
        return "replace"
    return None


def drop_variation(w, keys):
    model = w.tbl.model()
    try:
        rows = [model.rows[model.position(key)] for key in keys]
        return open_variation(w, [_row_clip(w, row) for row in rows])
    except (IndexError, KeyError, TypeError, OSError, RuntimeError, ValueError) as error:
        w.statusBar().showMessage(str(error), 5000)
        return False


def open_variation(w, items=None, parent=None):
    try:
        clips = list(items) if items is not None else _selected_result_clips(w)
        if not can_import(w, len(clips)):
            raise ValueError(tr("Select 2 to 8 Clips"))
        # A saved compound used as one source references its mix, not a nested copy of its project.
        clips = [{key: value for key, value in clip.items() if key != "compound"} for clip in clips]
    except (OSError, ValueError, RuntimeError) as error:
        w.statusBar().showMessage(str(error), 5000)
        return False

    choice = import_choice(parent or w, original_size(w), len(clips))
    if not choice:
        return False

    def prepare(worker):
        layers, issues = prepare_layers(clips, None, worker)
        if issues:
            raise ValueError("\n".join(issues))
        return layers, thumbnails([dict(layers=layers)], worker)

    w._stop()
    w._preview.warm_dsp()
    result = run_job(parent or w, tr("Prepare Create layers"), prepare)
    if result:
        layers, peaks = result
        view = _show(w, parent)
        if choice == "append":
            view.append_layers(layers, peaks)
        else:
            view.start(composition(layers), peaks, clips[0]["label"], preview=True)
        return True
    return False


def open_compound(w, clip, parent=None):
    scene = clip["compound"]
    peaks = run_job(parent or w, tr("Edit compound Clip…"), lambda worker: thumbnails([scene], worker))
    if peaks:
        _show(w, parent).start(scene, peaks, clip["label"], preview=False)


class CreateWorkspace(QScrollArea):
    def __init__(self, window):
        super().__init__()
        self.w = window
        self.scenes = []
        self.peaks = {}
        self.selected = Selection()
        self.sources = None
        self.search_scope = None
        self.history = []
        self.future = []
        self.last_edit = None
        self.locked = frozenset()
        self.seed = 0
        self.drag_job = None
        self.notice = ""
        self.audition = self.source = None
        self.setFrameShape(QFrame.NoFrame)
        self.setWidgetResizable(True)
        content = QWidget()
        content.setObjectName("workspace")
        body = QHBoxLayout(content)
        body.setContentsMargins(*([theme.INSET] * 4))
        body.setSpacing(theme.INSET)
        self.params = Parameters(window)
        side = QScrollArea()
        side.setFrameShape(QFrame.NoFrame)
        side.setWidgetResizable(True)
        side.setWidget(self.params)
        theme.round_panel(side)
        body.addWidget(side)
        editor = QVBoxLayout()
        editor.setSpacing(theme.GAP)
        body.addLayout(editor, 1)
        self.play_button = action(tr("Play selection"), self.toggle)
        self.play_button.setIcon(icon("play"))
        self.play_button.setCheckable(True)
        self.stop_button = button("stop", tr("Stop preview"))
        self.stop_button.clicked.connect(self.stop)
        self.meter = ElidedLabel()
        self.meter.setObjectName("secondary")
        self.all = action(tr("Select all"), self.select_all)
        self.clear_button = action(tr("Clear"), self.clear_batch)
        self.clear_button.setObjectName("clearBatch")
        self.clear_button.setIcon(icon("trash"))
        self.undo, self.redo = window.bCreateUndo, window.bCreateRedo
        self.undo.clicked.connect(self.restore)
        self.redo.clicked.connect(self.reapply)
        self.history_buttons()
        toolbar = line(self.play_button, self.stop_button, self.meter, self.all, self.clear_button)
        toolbar.setStretch(2, 1)
        editor.addLayout(toolbar)
        self.arrangement = Arrangement()
        self.warmup = QTimer(self)
        self.warmup.setSingleShot(True)
        self.warmup.setInterval(35)
        self.warmup.timeout.connect(self.prepare_audio)
        self.arrangement.horizontalScrollBar().valueChanged.connect(lambda: self.warmup.start())
        self.arrangement.selected.connect(self.select)
        self.arrangement.audition.connect(self.play)
        self.arrangement.play_group.connect(self.play_group)
        self.arrangement.drag_selection.connect(self.drag)
        self.arrangement.released.connect(self.cancel_drag)
        self.arrangement.lock_group.connect(self.toggle_lock)
        self.arrangement.offset_changed.connect(self.move_layer)
        self.arrangement.canvas.setContextMenuPolicy(Qt.CustomContextMenu)
        self.arrangement.canvas.customContextMenuRequested.connect(self.context_menu)
        editor.addWidget(self.arrangement, 1)
        self.name = QLineEdit()
        self.name.setPlaceholderText(tr("Clip name"))
        self.name.setClearButtonEnabled(True)
        self.save_button = action(tr("Save compound Clip"), self.save)
        self.save_button.setObjectName("addClip")
        self.export_button = action(tr("Export WAV…"), self.export)
        self.send_button = action(tr("Send to DAW…"), self.send)
        editor.addLayout(line(self.name, self.send_button, self.export_button, self.save_button))
        self.setWidget(content)
        self.side = side
        self.params.changed.connect(self.preview)
        self.params.switch.connect(self.switch)
        self.params.generate.connect(self.generate)
        self.undo_key = QShortcut(QKeySequence.Undo, self, self.restore, Qt.WidgetWithChildrenShortcut)
        self.redo_key = QShortcut(QKeySequence.Redo, self, self.reapply, Qt.WidgetWithChildrenShortcut)
        self.redo_key.setKeys([QKeySequence("Ctrl+Y"), QKeySequence("Ctrl+Shift+Z")])
        self.applied = self.params.values(0)
        self.applied_preset = self.params.presets.currentIndex()
        # The other mode starts with an independent, empty batch and undo/redo stacks.
        self.inactive = self.snapshot(), [], []
        self.refresh("")

    def showEvent(self, event):
        super().showEvent(event)
        self.fit_panel()
        self.warmup.start()

    def fit_panel(self):
        self.params.ensurePolished()
        self.side.setFixedWidth(max(342, self.params.minimumSizeHint().width() + 16))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.params.set_compact(self.height() < 680)

    def report(self, message):
        self.notice = message
        self.w.statusBar().showMessage(message, 4000)

    def clear_notice(self):
        if self.notice and self.w.statusBar().currentMessage() == self.notice:
            self.w.statusBar().clearMessage()
        self.notice = ""

    @property
    def group(self):
        return self.selected.group

    @property
    def layer(self):
        return self.selected.layer

    @property
    def selection(self):
        return self.selected.groups

    def focus_editor(self):
        if self.scenes:
            self.arrangement.setFocus()
        elif self.params.variation:
            self.params.variation_mode.setFocus()
        else:
            self.params.query.setFocus()

    def append_layers(self, layers, peaks):
        if not self.params.variation:
            self.switch()
        original = self.scenes[0]
        updated = dict(original, layers=original["layers"] + layers, alignment=None)
        if len(updated["layers"]) > 8:
            return
        self.record()
        self.reset_preview()
        self.scenes = [updated, *self.scenes[1:]]
        self.peaks = {**self.peaks, **peaks}
        self.params.bind(updated["layers"])
        self.selected = Selection().click(0, len(original["layers"]))
        self.preview(fresh=True)
        self.arrangement.setFocus()

    def start(self, scene, peaks, name, *, preview):
        if not self.params.variation:
            self.switch()
        self.record()
        self.reset_preview()
        self.set_locks(frozenset())
        self.name.setText(name)
        self.params.bind(scene["layers"])
        self.peaks, self.scenes = peaks, [scene]
        self.selected = Selection()
        self.seed = random.randrange(2 ** 30)
        self.applied = self.params.values(self.seed)
        if preview:
            self.preview(fresh=True)
        else:
            self.refresh(tr("Saved mix loaded · Roll again to generate variations."), animate=True)
        self.arrangement.setFocus()

    def switch(self):
        self.reset_preview()
        state, history, future = self.inactive
        outgoing = self.snapshot()
        # Keep the Create editor separate from the batch being auditioned or exported.
        if not self.params.variation and self.scenes:
            controls = self.params.values(self.seed)
            preset = self.params.presets.currentIndex()
            if controls != self.applied or preset != self.applied_preset:
                outgoing.draft = controls, preset
        self.inactive = outgoing, self.history, self.future
        self.history, self.future = history, future
        self.params.set_mode(not self.params.variation)
        self.load_batch(state)
        if state.draft:
            controls, preset = state.draft
            self.params.restore_values(controls)
            self.params.presets.setCurrentIndex(preset)
        self.focus_editor()

    def clear_batch(self):
        if not self.scenes:
            return
        self.record()
        self.reset_preview()
        self.scenes, self.peaks, self.sources = [], {}, None
        self.search_scope = None
        self.selected = Selection()
        self.set_locks(frozenset())
        self.name.clear()
        if self.params.variation:
            self.params.bind([])
        self.refresh("")
        self.focus_editor()

    def set_locks(self, locked):
        self.locked = locked
        # Keep group numbers stable when lowering the count or loading a smaller preset.
        minimum = max(locked) + int(not self.params.variation) if locked else 1
        with QSignalBlocker(self.params.count):
            self.params.count.setMinimum(minimum)
        self.params.count.setToolTip(tr("Unlock Group {0:02} to reduce the group count.", minimum) if locked else "")

    def toggle_lock(self, group):
        if not int(self.params.variation) <= group < len(self.scenes):
            return
        self.record()
        self.set_locks(self.locked ^ {group})
        self.arrangement.canvas.locked = self.locked
        self.arrangement.canvas.lock_target = group
        self.arrangement.canvas.lock_feedback.to(0, 100, start=1.)
        self.arrangement.canvas.update_hint()
        self.arrangement.canvas.update()

    def move_layer(self, row, offset):
        if not self.params.variation or not self.scenes:
            return
        original = self.scenes[0]
        layers = list(original["layers"])
        if not 0 <= row < len(layers) or layers[row]["offset"] == offset:
            return
        self.record()
        self.reset_preview()
        item = layers[row]
        layers[row] = dict(item, offset=offset, base=dict(item["base"], offset=offset))
        original = dict(original, layers=layers, alignment=None)
        fixed = {i: self.scenes[i] for i in self.locked}
        self.scenes = [original, *variants(original, self.applied, locked=fixed)] if len(self.scenes) > 1 else [original]
        self.selected = Selection().click(0, row)
        self.refresh(tr("Layer {0} · {1:+.2f} ms", row + 1, offset))
        self.arrangement.setFocus()

    def context_menu(self, pos):
        canvas = self.arrangement.canvas
        hit = canvas.hit(pos)
        if not hit:
            return
        group, row = hit
        menu = QMenu(self)
        locate = variation = lock = position = None
        if self.params.variation and not group:
            if row >= 0:
                menu_section(menu, tr("Layer"))
                position = menu.addAction(menu_icon("clock"), tr("Set layer offset…"))
        else:
            menu_section(menu, tr("Group"))
            locked = group in self.locked
            lock = menu.addAction(menu_icon("unlock" if locked else "lock"), tr("Unlock group") if locked else tr("Lock group"))
        if not self.params.variation:
            if row >= 0:
                locate = menu.addAction(menu_icon("list"), tr("Show in List"))
            variation = menu.addAction(menu_icon("variation"), tr("Make variations…"))
        menu_section(menu, tr("Group output"))
        outputs = {
            menu.addAction(menu_icon(symbol), control.text()): callback for symbol, control, callback in (
                ("send", self.send_button, self.send),
                ("export", self.export_button, self.export),
                ("clip_add", self.save_button, self.save),
            )
        }
        choice = menu.exec(canvas.mapToGlobal(pos))
        menu.deleteLater()
        if not choice:
            return
        scene = self.scenes[group]
        if choice in outputs:
            # A group command always targets this whole column, even after a layer or range selection.
            self.select(group)
            outputs[choice]()
        elif choice == position:
            value, ok = QInputDialog.getDouble(self, tr("Set layer offset…"), tr("Offset (ms)"),
                                               scene["layers"][row]["offset"], -10000., 10000., 2)
            if ok:
                self.move_layer(row, value)
        elif choice == lock:
            self.toggle_lock(group)
        elif choice == locate:
            layer = scene["layers"][row]
            self.w._show_in_library(layer["path"], layer.get("database"), prefer_list=True)
        elif choice == variation:
            choice = import_choice(self, original_size(self.w), len(scene["layers"]))
            if not choice:
                return
            keys = (source_key(item) for item in scene["layers"])
            peaks = {key: self.peaks[key] for key in keys}
            if choice == "append":
                self.append_layers(scene["layers"], peaks)
            else:
                self.start(scene, peaks, self.name.text(), preview=True)

    def snapshot(self):
        settings = self.applied if self.scenes else self.params.values(self.seed)
        preset = self.applied_preset if self.scenes else self.params.presets.currentIndex()
        return BatchState(self.scenes, self.peaks, self.selected, self.name.text(), self.sources,
                          settings, self.search_scope, self.locked, preset)

    def history_buttons(self):
        self.undo.setEnabled(bool(self.history))
        self.redo.setEnabled(bool(self.future))

    def record(self, control=None):
        now = time.monotonic()
        merge = control is not None and self.last_edit is control and now - self.edit_time < .5
        if self.scenes and not merge:
            self.history = self.history[-11:] + [self.snapshot()]
        self.last_edit, self.edit_time = control, now
        self.future.clear()
        self.history_buttons()

    def restore(self):
        self.navigate(self.history, self.future)

    def reapply(self):
        self.navigate(self.future, self.history)

    def navigate(self, source, destination):
        if not source:
            return
        self.reset_preview()
        destination.append(self.snapshot())
        self.load_batch(source.pop(), restore_scope=True)
        self.focus_editor()

    def load_batch(self, state, *, restore_scope=False):
        self.last_edit = None
        self.scenes, self.peaks, self.selected = state.scenes, state.peaks, state.selection
        self.name.setText(state.name)
        self.sources, self.search_scope = state.sources, state.search_scope
        self.seed = state.settings["seed"]
        self.set_locks(state.locked)
        # Search fields belong only to Create. Leave unsubmitted edits alone on a mode switch.
        if restore_scope and state.search_scope:
            query, keywords, databases = state.search_scope
            for library in self.params.menu.actions():
                library.setChecked(library.data() in databases)
            self.params.query.setText(query)
            self.params.advanced.setChecked(bool(keywords))
            for field, text in zip(self.params.item_fields, keywords):
                field.setText(text)
        if self.params.variation:
            self.params.bind(self.scenes[0]["layers"] if self.scenes else [])
        self.params.restore_values(state.settings)
        self.params.presets.setCurrentIndex(state.preset)
        self.history_buttons()
        self.refresh(tr("Previous batch restored.") if self.scenes else "", restore=True)

    def generate(self):
        self.clear_notice()
        params = self.params
        self.stop()
        seed = random.randrange(2 ** 30)
        if params.variation:
            if self.scenes:
                self.record()
                self.seed = seed
                self.preview(fresh=True)
            elif params.pending:
                open_variation(self.w)
            return
        text = params.query.text().strip()
        if len(self.locked) == int(params.count.value()):
            if len(self.scenes) > len(self.locked):
                # The requested range consists entirely of locked groups.
                self.record()
                self.scenes = self.scenes[:len(self.locked)]
                group = min(self.group, len(self.scenes) - 1)
                self.selected = self.selected.fit(len(self.scenes), len(self.scenes[group]["layers"]))
                self.refresh("")
            self.report(tr("Unlock a group or increase the group count to generate new sounds."))
            return
        keywords = params.item_keywords()
        queries = tuple(word or text for word in keywords)
        if not params.databases() or not (text or queries):
            self.report(tr("Enter keywords and choose a library."))
            return
        if "" in queries:
            missing = queries.index("")
            self.report(tr("Enter keywords for Item {0} or fill in the main search.", missing + 1))
            params.item_fields[missing].setFocus()
            return
        request = SearchRequest(params.databases(), text=text,
                                workspace=self.w.coldb.path, take_cache=self.w._wave_store.take_cache,
                                region_settings=RegionSettings.from_config(self.w._settings))
        values = params.values(seed)
        fixed = {i: self.scenes[i] for i in self.locked}
        previous = {source_key(item): self.peaks[source_key(item)] for s in fixed.values() for item in s["layers"]}
        sources = CreateSources(request, TakeSettings.from_config(self.w._settings))
        takes = self.w.takes
        if takes.edits and takes.all is not None and self.w._loaded_fp:
            edited = set(takes.all).difference(takes.edits[0][0])
            sources.local = (normalize_path(self.w._loaded_fp), self.w._audition._loaded_source,
                             tuple(takes.all), edited, sources.trim)
        result = run_job(self, tr("Generate variations"),
                         lambda worker: search_sounds(request, values, worker, sources=sources,
                                                      item_queries=queries, locked=fixed, previous=previous),
                         dialog_type=GenerationDialog)
        if not result:
            return
        scenes, peaks, hits, unavailable = result
        if not scenes:
            if sources.item_pools:
                empty = next((i for i, pool in enumerate(sources.item_pools) if not pool), None)
                if empty is not None:
                    self.report(tr("Item {0} has no usable sounds. Try different keywords.", empty + 1))
                    params.item_fields[empty].setFocus()
                else:
                    self.report(tr("Each item needs a different recording. Broaden the search."))
            else:
                self.report(tr("{0} usable sounds · Choose fewer layers or broaden the search.", hits))
            return
        self.record()
        self.search_scope = text, keywords, request.databases
        self.seed, self.sources = seed, sources
        self.scenes, self.peaks = scenes, peaks
        self.selected = Selection()
        self.name.setText(text or " ".join(dict.fromkeys(queries)))
        info = tr("{0} matches · {1} groups · {2} layers", hits, len(scenes), values["items"])
        if unavailable:
            self.report(info + tr(" · Some libraries are offline."))
        self.refresh(info, animate=True)
        self.arrangement.setFocus()

    def preview(self, fresh=False):
        if not self.params.variation or not self.scenes:
            return
        values = self.params.values(self.seed)
        fixed = {i: self.scenes[i] for i in self.locked}
        original = self.scenes[0]
        bypass = [self.params.bypass(i) for i in range(len(original["layers"]))]
        if any(item.get("bypass", []) != keys for item, keys in zip(original["layers"], bypass, strict=True)):
            layers = [dict(item, bypass=keys) for item, keys in zip(original["layers"], bypass, strict=True)]
            original = dict(original, layers=layers)
        elif not fresh and values == self.applied:
            return
        try:
            scenes = [original, *variants(original, values, locked=fixed)]
        except ValueError as error:
            self.seed = self.applied["seed"]
            self.params.restore_values(self.applied)
            self.params.bind(self.scenes[0]["layers"])
            self.refresh("")
            self.report(str(error))
            return
        playing = self.playing()
        if not fresh:
            control = self.params.edit_source
            self.record(control if hasattr(control, "singleStep") else None)
        self.stop()
        if len(self.scenes) == 1:
            self.selected = Selection().click(1)
        self.scenes = scenes
        group = min(self.selected.group, len(scenes) - 1)
        self.selected = self.selected.fit(len(scenes), len(scenes[group]["layers"]))
        self.refresh(tr("Original + {0} variations", len(scenes) - 1), animate=fresh)
        if playing:
            self.play()

    def refresh(self, message, animate=False, *, restore=False):
        self.fit_panel()
        self.applied = self.params.values(self.seed)
        self.applied_preset = self.params.presets.currentIndex()
        ready = bool(self.scenes)
        for control in (self.play_button, self.stop_button, self.all, self.save_button, self.export_button, self.send_button):
            control.setEnabled(ready)
        self.clear_button.setEnabled(ready)
        self.params.offer_selection(self.w.tbl.selection_count())
        self.arrangement.display(self.scenes, self.peaks, self.params.variation, self.selected, animate, self.locked,
                                 restore=restore)
        self.show_count()
        if message:
            self.meter.setToolTip(message)
        if ready:
            self.warmup.start()
        else:
            self.w._preview.mixes.prepare([])

    def prepare_audio(self):
        if not self.scenes or not self.isVisible() or self.w._preview.closed:
            return
        mixes = self.w._preview.mixes
        width = max(1, self.arrangement.canvas.column_width)
        left = int(self.arrangement.horizontalScrollBar().value() / width)
        # Reserve one slot for the selection even when scrolled to the far edge.
        first = max(0, min(left, len(self.scenes) - (mixes.LIMIT - 1)))
        nearby = self.scenes[first:first + mixes.LIMIT]
        selected = self.scenes[self.group]
        mixes.prepare([selected, *(scene for scene in nearby if scene is not selected)])

    def select(self, group, layer=-1, modifiers=Qt.NoModifier):
        if layer >= len(self.scenes[group]["layers"]):
            return
        self.stop()
        self.selected = self.selected.click(group, layer, ctrl=bool(modifiers & Qt.ControlModifier),
                                            shift=bool(modifiers & Qt.ShiftModifier))
        self.arrangement.focus_group(self.selected)
        self.warmup.start()
        self.show_count()

    def select_all(self):
        if not self.scenes:
            return
        self.stop()
        self.selected = Selection(self.group, -1, frozenset(range(len(self.scenes))), self.group)
        self.arrangement.focus_group(self.selected)
        self.show_count()
        self.arrangement.setFocus()

    def show_count(self):
        if not self.scenes:
            self.meter.setText("")
        elif self.selected.rows is not None:
            self.meter.setText(tr("{0} layers selected", len(self.selected.rows)))
        else:
            self.meter.setText(tr("{0} selected", len(self.selection)))

    def playing(self):
        return bool(self.audition and self.audition.player and self.audition.player.playing)

    def play_group(self, group):
        stopping = self.playing() and group == self.group and self.selected.rows is None
        self.select(group)
        if not stopping:
            self.play()

    def play(self):
        if not self.scenes:
            return
        if self.playing():
            self.stop()
        if self.audition is None or self.w.player.playing or self.w._preview.pending:
            self.w._stop()
        if self.audition is None:
            self.audition = PreviewSession(self.w, self)
        scene = selected_mix(self.scenes[self.group], self.selected.rows)
        self.source = MixSource(scene, head=self.w._preview.mixes.get(scene))
        p = self.audition.borrow(self.tick, cursor=self.cursor_tick, reuse_output=True, status=self.report)
        p.configure_monitor(Monitor())
        p.processing = Processing()
        p.speed = p.clip_gain = 1.
        p.loop = False
        if p.load(tr("Layer mix"), file_info=self.source, reader_factory=self.source.open) and p.play(0):
            self.play_button.setChecked(True)
            self.cursor_tick()
            self.tick()
        else:
            self.play_button.setChecked(False)
            self.report(tr("Could not start layer preview. Check the audio device in Settings."))

    def cursor_tick(self):
        if self.playing():
            self.arrangement.set_time(self.audition.player.pos)

    def tick(self, *_):
        if self.playing():
            self.meter.setText(_peak(self.source.peak))

    def toggle(self):
        if self.playing():
            self.stop()
        else:
            self.play()

    def stop(self):
        if self.audition:
            if self.sender() is self.audition.player and self.playing():
                return
            self.audition.stop()
            if self.source and self.source.error:
                self.report(self.source.error)
        self.arrangement.set_time(None)
        self.play_button.setChecked(False)
        self.show_count()

    def cancel_drag(self):
        if self.drag_job:
            self.drag_cancelled = True
            self.drag_job.cancel()

    def reset_preview(self):
        self.clear_notice()
        self.cancel_drag()
        self.warmup.stop()
        self.stop()
        if self.audition and self.audition.player:
            self.audition.player.unload()
        self.source = None

    def release_audio(self):
        self.reset_preview()
        self.w._preview.mixes.prepare([])
        if self.audition:
            player = self.audition.player
            self.audition.close()
            if player:
                player.deleteLater()
            self.audition = self.source = None

    def chosen(self):
        return [self.scenes[i] for i in sorted(self.selection)]

    def save(self):
        self.stop()
        name = self.name.text().strip()
        if not name:
            self.name.setFocus()
            self.report(tr("Enter a Clip name."))
            return
        scenes = self.chosen()
        directory = Path(self.w.coldb.path).parent / "Compound Clips"
        result = run_job(self, tr("Save compound Clip"),
                         lambda worker: render_compounds(scenes, directory, name, worker))
        if not result:
            return
        clips, published = result
        try:
            group = current_bin(self.w)
            inserted = self.w.studio.save(clips, group)
        except (ValueError, sqlite3.Error, OSError) as error:
            for path, version in published:
                discard_transfer(path, version)
            self.report(str(error))
            return
        self.w.clips.added(group, inserted)
        if getattr(self.w, "picks", None):
            self.w.picks.populate(group)
        self.report(tr("Saved {0} compound Clips · Reopen from Clips to edit layers.", len(clips)))

    def export(self):
        self.stop()
        scenes = self.chosen()
        dialog = LayerExport(self, len(scenes), scenes[0]["rate"])
        try:
            if dialog.exec():
                options = dialog.values()
                done = run_job(self, tr("Export layers"), lambda worker: export_layers(scenes, *options, worker))
                if done:
                    paths, peak = done
                    self.meter.setText(_peak(peak))
                    self.report(tr("Exported {0} WAV files · Source references in {1}", len(paths) - 1, paths[-1]))
        finally:
            dialog.deleteLater()

    def stem_job(self):
        self.stop()
        columns = []
        for i in sorted(self.selection):
            scene = self.scenes[i]
            rows = sorted(self.selected.rows) if self.selected.rows is not None else audible(scene["layers"])
            columns.append((i + int(not self.params.variation), scene, rows))
        name = self.name.text().strip() or "Mix"
        directory = self.w.wav._transfer_dir
        return lambda worker: render_stems(columns, directory, name, worker)

    def drag(self):
        if self.drag_job or not self.scenes:
            return
        self.report(tr("Preparing stems · Keep holding the mouse button"))
        self.drag_cancelled = False
        self.drag_job = BatchWorker(self.stem_job(), self)
        self.drag_job.finished.connect(self.drag_ready)
        self.drag_job.start()

    def drag_ready(self):
        task, self.drag_job = self.drag_job, None
        task.deleteLater()
        if not task.result:
            self.report(task.error if task.error and not self.drag_cancelled else tr("Transfer cancelled"))
            return
        clips, published = task.result
        accepted = False
        try:
            if self.drag_cancelled or self.w._closing or not self.isVisible() or not QApplication.mouseButtons() & Qt.LeftButton:
                return
            paths = [clip["path"] for clip in clips]
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(path) for path in paths])
            mime.setText("\r\n".join(paths))
            drag = QDrag(self.arrangement.canvas)
            drag.setMimeData(mime)
            self.report(tr("Files ready · Drop into your DAW"))
            accepted = drag.exec(Qt.CopyAction) == Qt.CopyAction
            drag.deleteLater()
            if accepted:
                self.report(tr("Transferred {0:,} file(s)", len(paths)))
        finally:
            if not accepted:
                for path, version in published:
                    discard_transfer(path, version)
                self.report(tr("Transfer cancelled"))

    def send(self):
        from soundexplorer_services.automation import Session

        if not self.w._settings.get("mcp_reaper"):
            self.report(tr("Enable Connect to REAPER in Settings > Integrations and install the bridge."))
            return
        render = self.stem_job()
        session = Session()
        state = run_job(self, tr("Read REAPER project"), lambda _: reaper_bridge.context(session, self.w.bridge_directory))
        if not state:
            return
        if not state.get("stems"):
            self.report(tr("Update the SoundExplorer Bridge in Settings > Integrations and restart REAPER."))
            return
        result = run_job(self, tr("Send to DAW…"), render)
        if result:
            clips, published = result
            if not send_stems(self.w, self, clips, state, session):
                for path, version in published:
                    discard_transfer(path, version)
