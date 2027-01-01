"""Batch rendering and native placement using the existing REAPER bridge."""
from dataclasses import asdict
from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from soundexplorer_core.clips import AudioClip, handle
from soundexplorer_core.loops import clip_frames
from soundexplorer_core.studio import recording, validate_take
from soundexplorer_services import reaper_bridge
from soundexplorer_services.delivery import PRESETS, ExportOptions, export_take

from .batch import run_job
from .i18n import add_options, tr
from .spotting import takes_for_selection
from .studio_controls import DragDoubleSpinBox


def export_selection(w):
    if items := takes_for_selection(w):
        export_dialog(w, items)


def send_selection(w):
    if items := takes_for_selection(w):
        reaper_dialog(w, items)


def replace_selected_reaper_items(w):
    if items := takes_for_selection(w):
        reaper_replace_dialog(w, items)


def combo(items):
    control = QComboBox()
    add_options(control, items)
    return control


def _choose_option(parent, title, label, values, index, editable):
    choices = {tr(value): value for value in values}
    choice, accepted = QInputDialog.getItem(parent, title, label, list(choices), index, editable)
    return choices.get(choice, choice), accepted


def number(low, high, suffix):
    control = DragDoubleSpinBox()
    control.setRange(low, high)
    control.setSuffix(suffix)
    return control


class ExportDialog(QDialog):
    def __init__(self, w, batch):
        super().__init__(w)
        self.setWindowTitle(tr("Export {0} WAV files", len(batch)))
        self.resize(725, 500)
        self.settings = w._settings
        self.loops = [t for t in batch if t.get("loop")]
        self.only_loops = len(self.loops) == len(batch)
        self.presets = {key: asdict(value) for key, value in PRESETS.items()} | self.settings.get("export_presets", {})
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.preset = QComboBox()
        for name in self.presets:
            self.preset.addItem(tr(name) if name in PRESETS else name, name)
        top.addWidget(self.preset, 1)
        save = QPushButton(tr("Save preset…"))
        save.clicked.connect(self.save)
        top.addWidget(save)
        layout.addLayout(top)
        forms = QHBoxLayout()
        left, right = QFormLayout(), QFormLayout()
        forms.addLayout(left, 1)
        forms.addLayout(right, 1)
        layout.addLayout(forms)
        self.controls = {}

        def field(key, title, control, form=left):
            self.controls[key] = control
            form.addRow(title, control)

        field("template", tr("Name"), QLineEdit())
        self.controls["template"].setToolTip("{source}  {label}  {index}  {group}  {rate}  {start}  {end}")
        field("rate", tr("Rate"), combo([0, 44100, 48000, 88200, 96000, 176400, 192000]))
        self.controls["rate"].setItemText(0, tr("Original"))
        field("subtype", tr("Depth"), combo(["Original", "PCM_16", "PCM_24", "PCM_32", "FLOAT"]))
        self.controls["subtype"].setItemText(4, tr("32-bit float"))
        field("channels", tr("Channels"), combo(["Original", "Mono", "Stereo"] + [
            f"Channel {i}" for i in range(1, max(t["channels"] for t in batch) + 1)]))
        for index in range(3, self.controls["channels"].count()):
            self.controls["channels"].setItemText(index, tr("Channel {0}", index - 2))
        field("gain_mode", tr("Level"), combo(["Original", "Gain", "Peak", "LUFS"]))
        field("target", tr("Target"), number(-120, 36, " dB"))
        field("metadata", tr("Metadata"), combo(["Keep", "Strip", "Selected fields"]))
        field("fields", tr("Fields"), QLineEdit())
        for key, label in (("eq", tr("Apply EQ and channel processing")), ("speed", tr("Apply playback speed")),
                           ("reverse", tr("Apply reverse setting")), ("zero", tr("Snap to zero crossings"))):
            field(key, "", QCheckBox(label), right)
        for key, label in (("pre", tr("Pre-roll")), ("post", tr("Post-roll")), ("fade_in", tr("Fade in")), ("fade_out", tr("Fade out"))):
            field(key, label, number(0, 60000, " ms"), right)
        if self.loops:
            self.loop_info = QLabel()
            self.loop_info.setWordWrap(True)
            layout.addWidget(self.loop_info)
            self.controls["rate"].currentIndexChanged.connect(self.refresh)
            if any(t["loop"].get("bridge") is not None for t in self.loops):
                for i in (2, 3):
                    self.controls["gain_mode"].model().item(i).setEnabled(False)
        folder = QHBoxLayout()
        self.folder = QLineEdit(str(w.wav._transfer_dir))
        folder.addWidget(self.folder, 1)
        browse = QPushButton(tr("Folder…"))
        browse.clicked.connect(self.browse)
        folder.addWidget(browse)
        layout.addLayout(folder)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(tr("Export"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.preset.currentIndexChanged.connect(lambda: self.load(self.preset.currentData()))
        self.controls["metadata"].currentTextChanged.connect(self.refresh)
        self.controls["gain_mode"].currentTextChanged.connect(self.refresh)
        self.load(self.preset.currentData())

    def refresh(self):
        controls = self.controls
        controls["fields"].setEnabled(controls["metadata"].currentData() == "Selected fields")
        mode = controls["gain_mode"].currentData()
        controls["target"].setEnabled(mode != "Original")
        controls["target"].setSuffix(" LUFS" if mode == "LUFS" else " dB")
        if self.loops:
            frames = [round(clip_frames(t) * (controls["rate"].currentData() or t["rate"]) / (t["rate"] * t["speed"]))
                      for t in self.loops]
            sizes = str(min(frames)) if min(frames) == max(frames) else f"{min(frames)} – {max(frames)}"
            self.loop_info.setText(tr("Loop output · {0} frames · Uses saved cuts, crossfade, EQ, speed and direction. Extra fades, handles and zero snapping are skipped for loops.", sizes))

    def browse(self):
        path = QFileDialog.getExistingDirectory(self, tr("Export folder"), self.folder.text())
        if path:
            self.folder.setText(path)

    def load(self, name):
        data = self.presets[name]
        for key, widget in self.controls.items():
            value = data[key]
            if self.only_loops and key in ("pre", "post", "fade_in", "fade_out", "zero", "eq", "speed", "reverse"):
                value = int(key in ("eq", "speed", "reverse"))
                widget.setEnabled(False)
            if key == "gain_mode" and value in ("Peak", "LUFS") and not widget.model().item(2).isEnabled():
                value = "Original"
            if isinstance(widget, QComboBox):
                index = widget.findData(value)
                if index < 0:
                    widget.addItem(str(value), value)
                widget.setCurrentIndex(widget.findData(value))
            elif isinstance(widget, QCheckBox):
                widget.setChecked(value)
            elif isinstance(widget, QLineEdit):
                widget.setText(value)
            else:
                widget.setValue(value)
        if data.get("folder"):
            self.folder.setText(data["folder"])
        self.refresh()

    def options(self):
        values = {}
        for key, widget in self.controls.items():
            if isinstance(widget, QComboBox):
                values[key] = widget.currentData()
            elif isinstance(widget, QCheckBox):
                values[key] = widget.isChecked()
            elif isinstance(widget, QLineEdit):
                values[key] = widget.text()
            else:
                values[key] = widget.value()
        return ExportOptions(**values)

    def save(self):
        name, ok = QInputDialog.getText(self, tr("Save export preset"), tr("Name"))
        name = name.strip()
        if ok and name and name not in PRESETS:
            data = dict(asdict(self.options()), folder=self.folder.text())
            self.settings.setdefault("export_presets", {})[name] = self.presets[name] = data
            if self.preset.findData(name) < 0:
                self.preset.addItem(name, name)
            self.preset.setCurrentIndex(self.preset.findData(name))


def export_dialog(w, batch):
    dialog = ExportDialog(w, batch)
    accepted = dialog.exec()
    dialog.deleteLater()
    if not accepted or not dialog.folder.text().strip():
        return []
    folder = Path(dialog.folder.text().strip())
    options = dialog.options()

    def render(worker):
        completed = []
        failures = []
        for i, take in enumerate(batch, 1):
            worker.progress.emit(i - 1, len(batch), Path(take["path"]).name)
            try:
                path = export_take(take, folder, i, options, worker.isInterruptionRequested)
                completed.append((take, path))
            except InterruptedError:
                failures.append(tr("Export cancelled."))
                break
            except Exception as exc:
                failures.append(f"{Path(take['path']).name} · {exc}")
        return completed, failures

    result = run_job(w, tr("Export WAV files"), render)
    if not result:
        return []
    completed, failures = result
    for take, path in completed:
        w.studio.record(tr("Export"), take["path"], folder.name, dict(take=take, output=str(path), options=asdict(options)))
    message = tr("Exported {0} of {1} to {2}", len(completed), len(batch), folder)
    if failures:
        QMessageBox.warning(w, tr("Export report"), message + "\n" + "\n".join(failures[:10]))
    else:
        w.statusBar().showMessage(message, 8000)
    return [take for take, _ in completed]


class PlacementDialog(QDialog):
    def __init__(self, parent, state, batch):
        super().__init__(parent)
        self.batch = batch
        self.setWindowTitle(tr("Send to REAPER"))
        self.resize(770, 440)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("Project · {0}    Cursor · {1:.3f} s", state['project_name'], state['cursor'])))
        form = QFormLayout()
        layout.addLayout(form)
        self.mode = combo(["single", "sequence", "stack", "takes", "markers", "custom"])
        self.mode.setCurrentIndex(self.mode.findData("single" if len(batch) == 1 else "sequence"))
        self.source = combo(["reference", "render", "parameters"])
        self.base = combo(["edit_cursor", "time_selection"])
        self.interval = number(0, 86400, " s")
        self.interval.setDecimals(3)
        self.interval.setSpecialValueText(tr("End to end"))
        form.addRow(tr("Placement"), self.mode)
        form.addRow(tr("Source audio"), self.source)
        form.addRow(tr("Position"), self.base)
        form.addRow(tr("Sequence interval"), self.interval)
        self.table = QTableWidget(len(batch), 4)
        self.table.setHorizontalHeaderLabels([tr("Clip"), tr("Track"), tr("Offset"), tr("Marker")])
        self.table.setColumnWidth(0, 220)
        self.table.setColumnWidth(1, 190)
        self.table.setColumnWidth(2, 130)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.rows = []
        for i, take in enumerate(batch):
            self.table.setItem(i, 0, QTableWidgetItem(take.get("label") or Path(take["path"]).name))
            track = combo(["Selected tracks"])
            for t in state["tracks"]:
                track.addItem(t["name"], t["track_id"])
            offset = number(-86400000, 86400000, " ms")
            marker = QComboBox()
            for m in state["markers"]:
                if not m["region"]:
                    marker.addItem(f"{m['marker_id']} · {m['name']}", m["marker_id"])
            if i < marker.count():
                marker.setCurrentIndex(i)
            for col, field in enumerate((track, offset, marker), 1):
                self.table.setCellWidget(i, col, field)
            self.rows.append((track, offset, marker))
        layout.addWidget(self.table)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(tr("Preview placement"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.mode.currentTextChanged.connect(self.refresh)
        self.refresh()

    def refresh(self):
        mode = self.mode.currentData()
        self.interval.setEnabled(mode == "sequence")
        self.table.setColumnHidden(3, mode != "markers")
        self.base.setEnabled(mode != "markers")

    def values(self):
        return dict(mode=self.mode.currentData(), source_mode=self.source.currentData(),
                    interval_sec=self.interval.value() or None if self.interval.isEnabled() else None,
                    base_position=self.base.currentData() if self.base.isEnabled() else "edit_cursor",
                    items=[dict(track_id=t.currentData() if t.currentIndex() else None, offset_ms=o.value(),
                                marker_id=m.currentData() if self.mode.currentData() == "markers" else None,
                                speed=take.get("speed", 1), gain_db=take.get("gain", 0),
                                reverse=take.get("reverse", False), eq=take.get("processing")
                                if self.source.currentData() == "parameters" else None)
                           for (t, o, m), take in zip(self.rows, self.batch, strict=True)])


def prepare_placement(session, batch, state, params, ctx):
    from soundexplorer_mcp.schema import Prepare

    session.libraries = {"desktop": "local"}
    session.check()
    placements = []
    for take, item in zip(batch, params["items"], strict=True):
        info = recording(take["path"])
        if any(take[key] != info[key] for key in ("frames", "channels", "rate")):
            raise ValueError(tr("Audio changed. Review the clip."))
        validate_take(take)
        asset = session.register("local", dict(path=take["path"]))
        clip = AudioClip(
            handle("clip"), asset.id, take["start"], take["end"], take["anchor"], take["rate"],
            take["channels"], take.get("label", ""), 1, take.get("loop"), take.get("processing"),
            take.get("speed", 1), take.get("gain", 0), take.get("reverse", False),
        )
        session.clips[clip.clip_id] = clip
        placements.append(dict(item, clip_id=clip.clip_id))
    spec = Prepare(**dict(params, project_id=state["project_id"], items=placements))
    plan = reaper_bridge.transfer(session, "prepare_reaper_transfer", spec, ctx)
    if plan["version"] != state["version"]:
        raise ValueError(tr("Active project changed. Reopen placement."))
    return plan


def prepare_replacement(session, batch, state, source_mode, boundary, ctx):
    from soundexplorer_mcp.schema import PrepareReplace, ReplaceItem

    session.libraries = {"desktop": "local"}
    session.check()
    selected = state.get("selected_items", ())
    if len(selected) != len(batch):
        raise ValueError(tr("Select exactly {0} REAPER Item(s) before preparing the replacement.", len(batch)))
    items = []
    for take, old in zip(batch, selected, strict=True):
        info = recording(take["path"])
        if any(take[key] != info[key] for key in ("frames", "channels", "rate")):
            raise ValueError(tr("Audio changed. Review the clip."))
        validate_take(take)
        asset = session.register("local", dict(path=take["path"]))
        clip = AudioClip(
            handle("clip"), asset.id, take["start"], take["end"], take["anchor"], take["rate"],
            take["channels"], take.get("label", Path(take["path"]).stem), 1, take.get("loop"),
            take.get("processing"), take.get("speed", 1), take.get("gain", 0), take.get("reverse", False),
        )
        session.clips[clip.clip_id] = clip
        items.append(
            ReplaceItem(
                item_id=old["item_id"],
                take_id=old.get("take_id") or None,
                clip_id=clip.clip_id,
                boundary=boundary,
                speed=take.get("speed", 1),
                gain_db=take.get("gain", 0),
                reverse=take.get("reverse", False),
                eq=take.get("processing") if source_mode in ("parameters", "render") else None,
            )
        )
    spec = PrepareReplace(project_id=state["project_id"], source_mode=source_mode, items=items)
    plan = reaper_bridge.transfer(session, "prepare_reaper_replace", spec, ctx)
    if plan["version"] != state["version"]:
        raise ValueError(tr("Active project changed. Reopen the replacement preview."))
    return plan


def send_stems(w, parent, batch, state, session):
    """Return True once files might be referenced, even if the receipt is incomplete."""
    from soundexplorer_mcp.schema import Plan

    ctx = dict(bridge=w.bridge_directory, folder=w.wav._transfer_dir)
    plan = run_job(parent, tr("Check placement"), lambda _: reaper_bridge.prepare_stems(session, batch, state))
    if not plan:
        return False
    text = tr("{0} · {1:.3f} s\n{2} stems on {3} tracks · {4} new tracks",
              plan["project_name"], state["cursor"], len(batch), plan["track_count"], plan["new_tracks"])
    lines = [f"{item['position']:.3f} s    {item['track_name']}    {item['name']}" for item in plan["items"]]
    text += "\n\n" + "\n".join(lines[:12])
    if len(lines) > 12:
        text += tr("\n… and {0} more", len(lines) - 12)
    if QMessageBox.question(parent, tr("Insert layer columns into REAPER?"), text) != QMessageBox.Yes:
        return False
    key = Plan(plan_id=plan["plan_id"])

    def send(worker):
        worker.check()
        return reaper_bridge.transfer(session, "commit_reaper_transfer", key, dict(ctx, confirmed=True))

    result = run_job(parent, tr("Send layers to REAPER"), send)
    if result and result["status"] == "unknown":
        result = run_job(parent, tr("Check receipt"), lambda _: reaper_bridge.transfer(session, "get_transfer_status", key, ctx))
    if not result or result["status"] != "success":
        if result:
            QMessageBox.warning(parent, tr("Check REAPER"), result.get("message", "") + "\n" +
                                tr("Check the project before retrying. Plan {0}", key.plan_id))
        return session.plans[key.plan_id]["result"]["status"] not in ("prepared", "rejected")
    w.studio.record_placement(plan, batch)
    parent.message.setText(tr("Sent {0} layers to {1}", len(batch), plan["project_name"]))
    return True


def reaper_dialog(w, batch, *, parent=None):
    from soundexplorer_mcp.schema import Plan
    from soundexplorer_services.automation import Session

    parent = parent or w
    if not w._settings.get("mcp_reaper"):
        QMessageBox.information(parent, "REAPER", tr("Enable Connect to REAPER in Settings > Integrations and install the bridge."))
        return []
    session = Session()
    ctx = dict(bridge=w.bridge_directory, folder=w.wav._transfer_dir)
    state = run_job(parent, tr("Read REAPER project"), lambda worker: reaper_bridge.context(session, ctx["bridge"]))
    if not state:
        return []
    dialog = PlacementDialog(parent, state, batch)
    if any(t.get("loop") for t in batch):
        dialog.source.setCurrentIndex(dialog.source.findData("render"))
        dialog.source.setEnabled(False)
        dialog.source.setToolTip(tr("Loop crossfades require rendered audio"))
    accepted = dialog.exec()
    dialog.deleteLater()
    if not accepted:
        return []
    params = dialog.values()
    plan = run_job(parent, tr("Check placement"), lambda worker: prepare_placement(session, batch, state, params, ctx))
    if not plan:
        return []
    lines = [f"{item['position']:.3f} s   {item['track_name']}   {item['name']}" for item in plan["items"]]
    text = tr("{0} · {1} · {2} · {3} source clips\n", plan['project_name'], tr(plan['mode']), tr(plan['source_mode']), len(lines))
    text += "\n".join(lines[:12])
    if len(lines) > 12:
        text += tr("\n… and {0} more", len(lines) - 12)
    title = tr("Insert rendered audio into REAPER?") if plan["source_mode"] == "render" else tr("Insert audio into REAPER?")
    if QMessageBox.question(parent, title, text) != QMessageBox.Yes:
        return []
    key = Plan(plan_id=plan["plan_id"])

    def send(worker):
        worker.check()
        return reaper_bridge.transfer(session, "commit_reaper_transfer", key, dict(ctx, confirmed=True))

    result = run_job(parent, tr("Send to REAPER"), send)
    if result and result["status"] == "unknown":
        result = run_job(parent, tr("Check receipt"), lambda _: reaper_bridge.transfer(session, "get_transfer_status", key, ctx))
    if not result or result["status"] != "success":
        QMessageBox.warning(parent, tr("Check REAPER"), tr("Check the project before retrying. Plan {0}", key.plan_id))
        return []
    w.studio.record_placement(plan, batch)
    w.statusBar().showMessage(tr("Sent {0} clips to {1}", len(batch), plan['project_name']), 6000)
    return batch


def reaper_replace_dialog(w, batch):
    from soundexplorer_mcp.schema import Plan
    from soundexplorer_services.automation import Session

    if not w._settings.get("mcp_reaper"):
        QMessageBox.information(w, "REAPER", tr("Enable Connect to REAPER in Settings > Integrations and install the bridge."))
        return []
    session = Session()
    ctx = dict(bridge=w.bridge_directory, folder=w.wav._transfer_dir)
    state = run_job(w, tr("Read REAPER project"), lambda worker: reaper_bridge.context(session, ctx["bridge"]))
    if not state:
        return []
    if len(state.get("selected_items", ())) != len(batch):
        QMessageBox.information(
            w,
            tr("Replace REAPER Item"),
            tr("SoundExplorer has {0} source clip(s), while REAPER has {1} selected Item(s). Select the same number and try again.", len(batch), len(state.get('selected_items', ()))),
        )
        return []
    source_mode, accepted = _choose_option(
        w, tr("Replace selected REAPER Items"), tr("Source"), ["reference", "render", "parameters"], 0, False
    )
    if not accepted:
        return []
    boundary, accepted = _choose_option(
        w, tr("Replace selected REAPER Items"), tr("Boundary"), ["preserve", "trim", "pad", "reject"], 0, False
    )
    if not accepted:
        return []
    plan = run_job(
        w,
        tr("Check REAPER replacement"),
        lambda worker: prepare_replacement(session, batch, state, source_mode, boundary, ctx),
    )
    if not plan:
        return []
    lines = []
    for old, item in zip(state["selected_items"], plan["items"], strict=True):
        change = f"{item['source_length']:.3f} → {item['item_length']:.3f} s"
        lines.append(f"{old['item_id']} · {item['name']} · {change} · {tr(item['boundary'])}")
    capabilities = plan.get("capabilities", {})
    text = f"{plan['project_name']} · {tr(source_mode)} · {tr(boundary)}\n" + "\n".join(lines[:12])
    if len(lines) > 12:
        text += tr("\n… and {0} more", len(lines) - 12)
    if capabilities.get("unsupported"):
        text += tr("\nRender-only or boundary work · ") + ", ".join(capabilities["unsupported"])
    if any(item.get("length_delta") for item in plan["items"]):
        text += tr("\nItem lengths will change. REAPER keeps the existing position and fades.")
    if QMessageBox.question(w, tr("Replace selected REAPER Items?"), text) != QMessageBox.Yes:
        return []
    key = Plan(plan_id=plan["plan_id"])

    def send(worker):
        worker.check()
        return reaper_bridge.transfer(session, "commit_reaper_transfer", key, dict(ctx, confirmed=True))

    result = run_job(w, tr("Replace REAPER Items"), send)
    if result and result["status"] == "unknown":
        result = run_job(w, tr("Check receipt"), lambda _: reaper_bridge.transfer(session, "get_transfer_status", key, ctx))
    if not result or result["status"] != "success":
        QMessageBox.warning(w, tr("Check REAPER"), tr("Check the project before retrying. Plan {0}", key.plan_id))
        return []
    w.studio.record_placement(plan, batch)
    w.statusBar().showMessage(tr("Replaced {0} REAPER Item(s) in {1}", len(batch), plan['project_name']), 6000)
    return batch


def reaper_layers_dialog(w, scenes):
    """Send third-batch layer scenes through the same preview/confirm gate."""

    from soundexplorer_mcp.schema import LayerItem, Plan, PrepareLayers
    from soundexplorer_services.automation import Session

    if not scenes:
        return []
    if not w._settings.get("mcp_reaper"):
        QMessageBox.information(w, "REAPER", tr("Enable Connect to REAPER in Settings > Integrations and install the bridge."))
        return []
    session = Session()
    session.libraries = {"desktop": "local"}
    ctx = dict(bridge=w.bridge_directory, folder=w.wav._transfer_dir)
    state = run_job(w, tr("Read REAPER project"), lambda worker: reaper_bridge.context(session, ctx["bridge"]))
    if not state:
        return []
    source_modes = ["reference", "render", "parameters"]
    mode, accepted = _choose_option(w, tr("Send layers to REAPER"), tr("Source"), source_modes, 0, False)
    if not accepted:
        return []
    boundaries = ["preview", "trim", "pad"]
    boundary, accepted = _choose_option(w, tr("Send layers to REAPER"), tr("Common boundaries"), boundaries, 0, False)
    if not accepted:
        return []
    items = []
    batch = []
    for column, scene in enumerate(scenes):
        for item in scene["layers"]:
            asset = session.register("local", dict(path=item["path"]))
            clip = AudioClip(
                handle("clip"), asset.id, item["start"], item["end"], item["anchor"], item["rate"],
                item["channels"], item.get("label", Path(item["path"]).stem), 1, item.get("loop"),
                item.get("processing"), item.get("speed", 1), item.get("gain", 0), item.get("reverse", False),
            )
            session.clips[clip.clip_id] = clip
            items.append(
                LayerItem(
                    clip_id=clip.clip_id, column=column, offset_ms=item.get("offset", 0),
                    speed=item.get("speed", 1), gain_db=item.get("gain", 0), reverse=item.get("reverse", False),
                    pan=item.get("pan", 0),
                )
            )
            batch.append(dict(path=item["path"], start=item["start"], end=item["end"], anchor=item["anchor"]))
    spec = PrepareLayers(project_id=state["project_id"], source_mode=mode, boundary=boundary, items=items)
    plan = run_job(w, tr("Check layer transfer"), lambda worker: reaper_bridge.transfer(session, "prepare_reaper_layers", spec, ctx))
    if not plan:
        return []
    lines = [
        tr("Column {0} · {1:.3f}–{2:.3f} s · {3} layers", column['column'] + 1, column['start'], column['end'], len(column['items']))
        for column in plan["columns"]
    ]
    capabilities = plan.get("capabilities", {})
    if capabilities.get("unsupported"):
        lines.append(tr("Render-only parameters · ") + ", ".join(capabilities["unsupported"]))
    text = tr("{0} · {1} columns · {2}\n", plan['project_name'], len(plan['columns']), tr(mode)) + "\n".join(lines[:16])
    if plan.get("requires_confirmation"):
        text += tr("\nBoundary adjustments are included in this plan.")
    if QMessageBox.question(w, tr("Insert layer columns into REAPER?"), text) != QMessageBox.Yes:
        return []
    key = Plan(plan_id=plan["plan_id"])

    def send(worker):
        worker.check()
        return reaper_bridge.transfer(session, "commit_reaper_transfer", key, dict(ctx, confirmed=True))

    result = run_job(w, tr("Send layers to REAPER"), send)
    if result and result["status"] == "unknown":
        result = run_job(w, tr("Check receipt"), lambda _: reaper_bridge.transfer(session, "get_transfer_status", key, ctx))
    if not result or result["status"] != "success":
        QMessageBox.warning(w, tr("Check REAPER"), tr("Check the project before retrying. Plan {0}", key.plan_id))
        return []
    w.studio.record_placement(plan, batch)
    w.statusBar().showMessage(tr("Sent {0} layers to {1}", len(plan['items']), plan['project_name']), 6000)
    return batch
