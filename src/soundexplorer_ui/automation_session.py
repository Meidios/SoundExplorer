"""Local control endpoint. All workspace reads and edits are made on the Qt thread."""

import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject, Qt, QTimer, Signal, Slot
from PySide6.QtNetwork import QLocalServer
from PySide6.QtWidgets import QApplication, QCheckBox, QFileDialog, QMessageBox

from soundexplorer_core.clips import RequestError
from soundexplorer_core.storage import normalize_path
from soundexplorer_mcp import MAX_REPLY, MAX_REQUEST, pipe_name
from soundexplorer_mcp.schema import COLLECTION_WRITES, SELECTION_TOOLS, TOOLS, WORKSPACE_TOOLS
from soundexplorer_services.automation import Session
from soundexplorer_services.preferences import authorized_libraries
from soundexplorer_services.sample_exchange import StagedAudio
from soundexplorer_ui.i18n import tr
from soundexplorer_ui.results import TableSelection


class AutomationHub(QObject):
    def __init__(self, window, paths):
        super().__init__(window)
        self.paths = paths
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.UserAccessOption)
        self.server.newConnection.connect(self.accept)
        self.lock = QLockFile(str(paths.config / "automation.lock"))
        self.clients = set()
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="automation")
        self.busy = None
        self.confirming = False
        window.wav.playingChanged.connect(self.mark_played)
        self.configure()

    def mark_played(self, playing):
        w = self.parent()
        if playing and w._active_tab and w._active_tab.candidates and w._loaded_fp:
            self.mark_candidates({normalize_path(w._loaded_fp)}, "Auditioned")

    def mark_candidates(self, paths, status):
        for tab in self.parent()._tabs:
            if tab.candidates:
                for row in tab.candidates[0]:
                    if normalize_path(row["path"]) in paths:
                        row.setdefault("candidate_status", set()).add(status)

    def pause(self):
        for client in tuple(self.clients):
            client.socket.abort()
            client.disconnect_session()
        if self.server.isListening():
            self.server.close()
            self.lock.unlock()

    def configure(self):
        self.pause()
        w = self.parent()
        if w._settings.get("mcp_enabled") is True:
            if not self.lock.tryLock(0) or not self.server.listen(pipe_name()):
                self.lock.unlock()
                w.statusBar().showMessage(tr("MCP unavailable. Check for another SoundExplorer instance."), 10000)
        if w._active_tab and w._active_tab.authorized_only:
            w._refresh(selection=TableSelection())

    def close(self, shutdown):
        self.pause()
        shutdown.stop_pool(self.pool)

    @Slot()
    def accept(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            if len(self.clients) >= 12:
                socket.abort()
                socket.deleteLater()
                continue
            client = Client(self, socket)
            self.clients.add(client)
            client.receive()

    def libraries(self):
        w = self.parent()
        return authorized_libraries(w._settings, w.dbmgr)

    def probe_bridge(self):
        from soundexplorer_services.reaper_bridge import context

        return self.pool.submit(context, Session(), self.paths.config.parent / "reaper-v1")

    def selected_sources(self):
        table = self.parent().tbl
        model = table.model()
        return [
            (model.source_for_key(key), path)
            for path, key in zip(table.get_selected_paths(), table.get_selected_keys(), strict=False)
        ]

    def snapshot(self, name, *, use_selection=False):
        w = self.parent()
        libs = self.libraries()
        cfg = w._settings
        permissions = {
            k: cfg.get("mcp_" + k) is True
            for k in ("workspace", "collections", "playback", "audio", "handoff", "reaper", "render")
        }
        if name == "register_reference_audio" and cfg.get("mcp_matching", True) is not True:
            raise RequestError("Offline matching disabled.")
        if name in WORKSPACE_TOOLS and not permissions["workspace"]:
            raise RequestError("Workspace control disabled.")
        if name in COLLECTION_WRITES and not permissions["collections"]:
            raise RequestError("Enable Create and add to collections in Settings > Integrations.")
        if (name in COLLECTION_WRITES or name == "open_collection") and not libs:
            raise RequestError("Authorize a library in Settings > Integrations.")
        if name in ("prepare_audio_transfer", "commit_audio_transfer") and not permissions["handoff"]:
            raise RequestError("Source WAV export disabled.")
        if name in SELECTION_TOOLS or name == "register_reference_audio":
            if not libs or cfg.get("mcp_enabled") is not True:
                raise RequestError("Authorize a library in Settings > Integrations.")
            if name in SELECTION_TOOLS:
                if not 1 <= w.tbl.selection_count() <= 8:
                    raise RequestError("Select between one and eight sources.")
                use_selection = True
        if name == "audition" and not permissions["playback"]:
            raise RequestError("Playback disabled.")
        if name == "preview_audio" and not permissions["audio"]:
            raise RequestError("Audio sharing disabled.")
        if ("reaper" in name or name == "get_transfer_status") and not permissions["reaper"]:
            raise RequestError("REAPER access disabled.")
        ctx = dict(
            libraries=libs,
            bridge=self.paths.config.parent / "reaper-v1",
            folder=w.wav._transfer_dir,
            segment_cache=w._wave_store.take_cache,
            shared=self.paths.data / "collections.db",
            settings=cfg.copy(),
            public=dict(permissions=permissions, backend="desktop"),
        )
        if name in ("search_sounds", "find_similar", "find_similar_reference"):
            ctx["shared"] = Path(w.db.path).parent / "collections.db"
        if name == "get_library_permissions":
            ctx["public"].update(
                enabled=cfg.get("mcp_enabled") is True,
                libraries=[dict(name=key, authorized=key in libs) for key in w.dbmgr.list_libs()],
            )
        if name == "list_libraries":
            ctx["collections"] = [dict(id=i, name=title) for i, title in w.coldb.list_collections()] if libs else []
        if name == "get_context" or use_selection:
            selected = self.selected_sources()
            if use_selection and not 1 <= len(selected) <= 100:
                raise RequestError("Select between 1 and 100 files.")
            if any(db not in libs.values() for db, _ in selected):
                if use_selection:
                    raise RequestError("Selection includes a file outside the authorized libraries.")
                selected = []
            ctx["selected"] = selected[:100]
            ctx["public"]["selected_count"] = len(selected)
        if name in SELECTION_TOOLS and len(selected) == 1:
            if w._preview.pending:
                raise RequestError("Wait for the waveform to load.")
            if w._loaded_fp == selected[0][1]:
                ctx["wave_range"] = w.wav.timeline.selection
        if name == "get_context":
            if w._lib_name in libs:
                ctx["public"].update(
                    library=w._lib_name,
                    query=w.inp.text(),
                    collection_id=w._collection_filter,
                    favorites_only=w._show_marked_only,
                    filters=asdict(w._filters),
                )
            if len(ctx["selected"]) == 1 and w._loaded_fp == ctx["selected"][0][1] and not w._preview.pending:
                ctx["public"].update(
                    selection=w.wav.timeline.selection,
                    playing=w.player.playing,
                    frame=w.player.current_frame,
                    total_frames=w.wav.timeline.frames,
                )
        return ctx


class Client(QObject):
    finished = Signal(object)

    def __init__(self, hub, socket):
        super().__init__(hub)
        self.hub = hub
        self.w = hub.parent()
        self.socket = socket
        socket.setParent(self)
        socket.setReadBufferSize(MAX_REQUEST + 1)
        socket.disconnected.connect(self.disconnect_session)
        socket.readyRead.connect(self.receive)
        self.finished.connect(self.completed, Qt.QueuedConnection)
        self.session = Session()
        self.busy = False
        self.waiting = QTimer(self, interval=16)
        self.waiting.timeout.connect(self.check_pending)
        self.w._search.ready.connect(self.collection_ready)
        self.w._search.failed.connect(self.collection_failed)
        self.deadline = QTimer(self, interval=120000, singleShot=True)
        self.deadline.timeout.connect(socket.abort)
        self.pending = None
        self.displayed = None

    @Slot()
    def disconnect_session(self):
        self.session.cancel.set()
        self.hub.clients.discard(self)
        if self.hub.busy is self:
            self.hub.busy = None
        self.waiting.stop()
        self.deadline.stop()
        if not self.busy or self.pending is not None:
            self.deleteLater()

    def confirm(self, plan):
        if self.hub.confirming or QApplication.activeModalWidget():
            raise RequestError("Close the active dialog and try again.")
        render = plan["source_mode"] == "render"
        if render and self.w._settings.get("mcp_render") is not True:
            raise RequestError("Render permission disabled.")
        if self.session.approved and not render:
            return True
        box = QMessageBox(self.w)
        box.setWindowTitle(tr("Send to REAPER"))
        box.setTextFormat(Qt.PlainText)
        box.setText(tr("{0}   ·   {1} clips   ·   {2}", plan["project_name"], len(plan["items"]), tr(plan["mode"])))
        lines = [
            f"{i['track_name']}   {i['position']:.4f} s   {i['name']}   ({i['length']:.4f} s)" for i in plan["items"]
        ]
        box.setInformativeText(
            (tr("Write new WAVs to Transfer and insert") if render else tr("Insert source references"))
            + "\n\n"
            + "\n".join(lines[:6])
            + (tr("\nSee details for all placements.") if len(lines) > 6 else "")
        )
        box.setDetailedText("\n".join(lines))
        box.setStandardButtons(QMessageBox.Ok | QMessageBox.Cancel)
        box.button(QMessageBox.Ok).setText(tr("Insert"))
        box.setDefaultButton(QMessageBox.Cancel)
        remember = QCheckBox(tr("Allow reference inserts for this connection"))
        if not render:
            box.setCheckBox(remember)
        self.hub.confirming = True
        try:
            accepted = box.exec() == QMessageBox.Ok
            if accepted and not render:
                self.session.approved = remember.isChecked()
            return accepted
        finally:
            self.hub.confirming = False
            box.deleteLater()

    def choose_reference(self):
        return QFileDialog.getOpenFileName(self.w, tr("Choose a local reference WAV"), "", "WAV (*.wav *.WAV)")[0]

    def confirm_audio_transfer(self, plan, folder):
        lines = [tr("Export these layers in order to the shared Transfer folder?")]
        for i, item in enumerate(plan["items"], 1):
            lines.append(
                f"{i}. {self.session.assets[item['asset_id']].path}\n"
                f"[{item['start_frame']}, {item['end_frame']}) · {item['sample_rate']} Hz · "
                f"{item['channels']} ch · {item['subtype']}"
            )
        lines.extend([str(Path(folder) / plan["transfer_id"]),
                      tr("Other local applications can read these files. Revoking access cannot recall copies.")])
        box = QMessageBox(self.w)
        box.setWindowTitle(tr("Confirm original audio export"))
        box.setTextFormat(Qt.PlainText)
        box.setText("\n\n".join(lines))
        box.setStandardButtons(QMessageBox.Ok | QMessageBox.Cancel)
        box.setDefaultButton(QMessageBox.Cancel)
        try:
            return box.exec() == QMessageBox.Ok
        finally:
            box.deleteLater()

    def check_selection(self):
        current = self.hub.snapshot(self.name)
        if any(self.ctx.get(k) != current.get(k) for k in ("libraries", "selected", "folder", "wave_range")):
            raise RequestError("Permissions, selection or Transfer folder changed. Select again.")

    def state(self):
        w = self.w
        return (
            w._active_tab,
            w._preview.generation,
            w._search.generation,
            w.wav.timeline.selection,
            w.player.playing,
            w.inp.text(),
            tuple(w.tbl.get_selected_paths()) if self.name == "select_results" else None,
        )

    def collection_target(self):
        p = self.params
        for cid, title in self.w.coldb.list_collections():
            if p.collection_id == cid or p.name == title:
                return dict(collection_id=cid, name=title)
        raise RequestError("Collection unavailable. Check list_libraries.")

    @Slot()
    def receive(self):
        if self.session.cancel.is_set():
            return
        if self.socket.bytesAvailable() > MAX_REQUEST or self.busy:
            self.socket.abort()
            return
        if not self.socket.canReadLine():
            return
        self.busy = True
        try:
            msg = json.loads(bytes(self.socket.readLine()))
            self.name = msg["tool"]
            self.params = p = TOOLS[self.name][0].model_validate(msg["args"])
            ctx = self.hub.snapshot(self.name, use_selection=self.name == "add_to_collection" and p.use_selection)
            if self.name == "get_context" and self.active_clip():
                ctx["public"]["clip"] = self.displayed[0].public()
            if self.name == "update_clip":
                self.original = self.state()
            if self.name in WORKSPACE_TOOLS or self.name in COLLECTION_WRITES:
                if self.hub.busy or QApplication.activeModalWidget() or self.w._library_activation.isActive():
                    raise RequestError("Workspace busy. Try again after the current operation.")
                self.hub.busy = self
                self.original = self.state()
            if self.name in ("open_collection", "add_to_collection"):
                ctx["collection"] = self.collection_target()
            if self.name == "register_reference_audio":
                ctx["chosen_wav"] = self.choose_reference()
                if not ctx["chosen_wav"]:
                    raise RequestError("Reference cancelled.")
            if self.name == "commit_audio_transfer":
                plan = self.session.exchange.pending(p, ctx)
                if not self.confirm_audio_transfer(plan, ctx["folder"]):
                    self.session.exchange.plan = None
                    raise RequestError("Export cancelled.")
                self.ctx = ctx
                self.check_selection()
                ctx["confirmed"] = True
            if self.name == "commit_reaper_transfer":
                entry = self.session.plans[p.plan_id]
                if entry["result"]["status"] == "prepared":
                    if not self.confirm(entry["plan"]):
                        raise RequestError("Insert cancelled.")
                    ctx["confirmed"] = True
            if self.session.cancel.is_set() or self.w._closing:
                self.deleteLater()
                return
            self.ctx = ctx
            self.deadline.start()
            if self.name == "create_collection":
                cid, created = self.w.coldb.create_collection(p.name)
                if created:
                    self.w._update_col_list()
                self.reply(dict(collection_id=cid, name=p.name, created=created))
                return
            if self.name == "open_collection":
                self.open_collection()
                return
            work = self.hub.pool.submit(self.session.run, self.name, p, ctx)
            work.add_done_callback(self.finished.emit)
        except RequestError as e:
            self.reply(dict(error=str(e)))
        except sqlite3.Error:
            self.reply(dict(error="Collection database unavailable."))
        except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
            self.reply(dict(error="Invalid arguments, tool or session handle."))

    def reply(self, result):
        self.waiting.stop()
        self.deadline.stop()
        self.pending = None
        self.busy = False
        if self.hub.busy is self:
            self.hub.busy = None
        if self.session.cancel.is_set():
            self.deleteLater()
            return
        try:
            raw = json.dumps(result, allow_nan=False, ensure_ascii=False).encode() + b"\n"
        except (ValueError, UnicodeError):
            raw = b'{"error":"Invalid metadata or non-finite measurement."}\n'
        if len(raw) > MAX_REPLY:
            raw = b'{"error":"Result too large. Request a smaller page."}\n'
        self.socket.write(raw)
        self.socket.flush()
        if self.socket.canReadLine():
            QTimer.singleShot(0, self, self.receive)

    @Slot(object)
    def completed(self, work):
        value = None
        try:
            if self.session.cancel.is_set():
                self.deleteLater()
                if not work.cancelled() and work.exception() is None:
                    value = work.result()
                return
            value = work.result()
            if self.ctx["libraries"] != self.hub.libraries():
                raise RequestError("Library access changed. Repeat the search.")
            if self.name == "update_clip":
                value["selection_updated"] = self.update_displayed()
            if self.name in ("commit_reaper_transfer", "get_transfer_status") and value.get("status") == "success":
                clips = [self.session.clips[item["clip_id"]] for item in value["items"]]
                entry = self.session.plans[value["plan_id"]]
                if not entry.get("usage_recorded"):
                    self.w.studio.record_placement(entry["plan"], [
                        dict(path=self.session.assets[clip.asset_id].path, start=clip.start_frame, end=clip.end_frame)
                        for clip in clips
                    ])
                    entry["usage_recorded"] = True
                self.hub.mark_candidates(
                    {normalize_path(self.session.assets[clip.asset_id].path) for clip in clips}, "Sent to REAPER"
                )
                self.w.statusBar().showMessage(tr("REAPER confirmed {0} clips", len(clips)), 6000)
            if self.hub.busy is self:
                if self.state() != self.original or QApplication.activeModalWidget():
                    raise RequestError("Workspace changed. Select again.")
                if self.name in SELECTION_TOOLS or self.name == "register_reference_audio":
                    self.check_selection()
                    if self.name == "commit_audio_transfer":
                        if not self.socket.isValid() or self.w._closing:
                            raise RequestError("Session closed.")
                        value = value.publish()
                    self.reply(value)
                elif self.name == "add_to_collection":
                    self.add_to_collection(value)
                elif self.name == "select_results":
                    self.select_results(value)
                else:
                    self.present(*value)
            else:
                self.reply(value)
        except RequestError as e:
            self.reply(dict(error=str(e)))
        except KeyError:
            self.reply(dict(error="Unknown or expired handle, library or plan."))
        except Exception as e:
            self.reply(
                dict(error=f"{self.name} failed ({type(e).__name__}). Check media availability and project state.")
            )
        finally:
            if isinstance(value, StagedAudio):
                value.temporary.cleanup()

    def add_to_collection(self, assets):
        w = self.w
        target = self.ctx["collection"]
        if w._settings.get("mcp_collections") is not True or self.collection_target() != target:
            raise RequestError("Collection or permission changed. Check the target again.")
        if self.params.use_selection and self.hub.selected_sources() != self.ctx["selected"]:
            raise RequestError("Selection changed. Select again.")
        cid = target["collection_id"]
        added = w.coldb.add_to_collection(cid, [asset.path for asset in assets])
        if added:
            w._update_col_list()
            if w._collection_filter == cid:
                w._refresh()
        self.reply(dict(target, added=added, already_present=len(assets) - added))

    def open_collection(self):
        w = self.w
        target = self.ctx["collection"]
        libraries = self.ctx["libraries"]
        library = w._lib_name if w._lib_name in libraries else next(iter(libraries))
        idx = w._add_tab(
            "Col: " + target["name"][:15],
            lib_name=library,
            collection_id=target["collection_id"],
            authorized_only=True,
        )
        if w._active_tab is not w._tabs[idx]:
            w._on_tab_close(idx)
            raise RequestError("Could not open the collection library.")
        self.pending = w._search.generation
        self.waiting.start()

    @Slot(int, object)
    def collection_ready(self, generation, result):
        if self.pending == generation and self.w._search.generation == generation:
            self.reply(dict(self.ctx["collection"], files=len(result.rows)))

    @Slot(int, str)
    def collection_failed(self, generation, message):
        if self.pending == generation:
            self.reply(dict(error="Collection search failed. Check library availability."))

    def select_results(self, assets):
        w = self.w
        model = w.tbl.model()
        paths = tuple(asset.path for asset in assets)
        selection = TableSelection(paths, paths[0])
        if all(model.source_for(a.path) == a.database for a in assets):
            w._results.pending_selection = None
            w.tbl.restore_selection(selection)
            w.tbl.scrollTo(w.tbl.currentIndex())
            w._request_preview(False, 0)
        else:
            rows = [dict(asset.row, candidate_note=f"#{index}\n") for index, asset in enumerate(assets, 1)]
            sources = {normalize_path(asset.path): asset.database for asset in assets}
            w._add_tab("AI · Selection", candidates=(rows, sources, {}), selection=selection)
        self.reply(dict(selected=len(assets), asset_ids=[asset.id for asset in assets]))

    def active_clip(self):
        if not self.displayed:
            return False
        clip, generation = self.displayed
        return (
            generation == self.w._preview.generation
            and self.w.wav.timeline.selection == (clip.start_frame, clip.end_frame)
            and self.session.assets[clip.asset_id].database in self.hub.libraries().values()
        )

    def update_displayed(self):
        if not self.active_clip() or self.hub.busy or self.original != self.state() or QApplication.activeModalWidget():
            return False
        old, generation = self.displayed
        if old.clip_id != self.params.clip_id or old.revision != self.params.revision:
            return False
        clip = self.session.clips[old.clip_id]
        wave = self.w.wav
        if (old.start_frame, old.end_frame) in wave.candidates:
            idx = wave.candidates.index((old.start_frame, old.end_frame))
            wave.candidates[idx] = (clip.start_frame, clip.end_frame)
        wave.select_frames(clip.start_frame, clip.end_frame)
        self.displayed = (clip, generation)
        return True

    def present(self, assets, clips):
        w = self.w
        p = self.params
        if not assets:
            w._stop()
            self.reply(dict(playing=False))
            return
        if self.name == "show_results":
            if p.reasons and len(p.reasons) != len(assets):
                raise RequestError("Provide one reason per candidate.")
            rows = {}
            sources = {}
            markers = {}
            for index, asset in enumerate(assets):
                key = normalize_path(asset.path)
                reason = p.reasons[index] if p.reasons else ""
                row = rows.setdefault(key, dict(asset.row, candidate_note=""))
                row["candidate_note"] += f"#{index + 1}   {reason}\n"
                sources[key] = asset.database
                if clips:
                    clip = clips[index]
                    markers.setdefault(key, []).append((clip.start_frame, clip.end_frame))
            w._add_tab("AI · " + p.title, candidates=(list(rows.values()), sources, markers))
            self.reply(dict(shown=len(assets), files=len(rows)))
            return
        asset = assets[0]
        path = asset.path
        model = w.tbl.model()
        if model.source_for(path) != asset.database:
            w._add_tab(
                "AI · Preview",
                candidates=([dict(asset.row, candidate_note="Preview\n")], {normalize_path(path): asset.database}, {}),
            )
        from PySide6.QtCore import QItemSelectionModel, QSignalBlocker

        model = w.tbl.model()
        pos = model.position(path)
        if pos is None:
            raise RequestError("Cannot display material.")
        model.expose(pos + 1)
        with QSignalBlocker(w.tbl):
            w.tbl.selectionModel().setCurrentIndex(
                model.index(pos, 0), QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows
            )
        w.tbl.scrollTo(model.index(pos, 0))
        w._results.pending_selection = None
        w._request_preview(False, 0)
        self.pending = (w._preview.generation, path, clips[0] if clips else None, time.monotonic() + 20)
        self.waiting.start()

    @Slot()
    def check_pending(self):
        w = self.w
        if self.name == "open_collection":
            if self.pending != w._search.generation:
                self.reply(dict(error="Collection search superseded."))
            return
        generation, path, clip, deadline = self.pending
        if generation != w._preview.generation or time.monotonic() > deadline or w.tbl.get_selected_paths() != [path]:
            self.reply(dict(error="Preview superseded or timed out."))
            return
        if w._preview.pending:
            return
        if (
            not w._prepared
            or w._loaded_fp != path
            or (clip and (clip.end_frame > w.player.frames or clip.sample_rate != w.player.sr))
        ):
            self.reply(dict(error="Preview unavailable or changed."))
            return
        if clip:
            if w.wav.timeline.selection is not None or w.wav._mode is not None:
                self.reply(dict(error="Manual selection took priority."))
                return
            w.wav.select_frames(clip.start_frame, clip.end_frame)
            self.displayed = (clip, generation)
            if getattr(self.params, "zoom", False):
                w.wav.fit_selection()
        if self.name == "audition":
            w.bLoop.setChecked(self.params.action == "loop")
            w._play_from(clip.start_frame if clip else 0)
            if not w.player.playing:
                self.reply(dict(error="Playback could not start."))
                return
        self.reply(dict(playing=w.player.playing, selection=w.wav.timeline.selection))
