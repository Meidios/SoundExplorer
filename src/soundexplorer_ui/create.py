"""CREATE quick entry point for search-driven layered sound design."""
from __future__ import annotations

import sqlite3
from dataclasses import asdict
from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from soundexplorer_core.create import MAX_LAYERS, MIN_LAYERS, MODES, make_recipe, validate_recipe
from soundexplorer_core.source_identity import SourceIdentity, normalize_path
from soundexplorer_core.studio import recording
from soundexplorer_services.layer_mix import inspect_source

from . import theme
from .batch import run_job
from .chrome import describe
from .i18n import add_options, tr
from .icons import menu_icon
from .layer_options import Picker
from .studio_controls import action, numeric


def _pool_for_search(window):
    request = getattr(getattr(window, "_search", None), "_request", None)
    if request is None:
        return None
    return dict(
        kind="Same query",
        duration=0,
        level=0,
        text=request.text,
        folder=request.folder,
        filters=asdict(request.filters),
        databases=list(map(str, request.databases)),
        paths=list(request.collection) if request.collection is not None else None,
        favorites=sorted(request.favorites) if request.favorites is not None else None,
        segment=bool(request.segment),
        segment_deduplicate=bool(request.segment_deduplicate),
        reference=request.reference,
        reference_bounds=list(request.reference_bounds) if request.reference_bounds else None,
        external_reference=bool(request.external_reference),
        weights=dict(request.weights) if request.weights else None,
    )


def _row_clip(window, row):
    model = window.tbl.model()
    database = model.source_for_row(row) or model.source_for(row.get("path", ""))
    clip = recording(row["path"], str(database) if database else None)
    start = row.get("start_frame")
    end = row.get("end_frame")
    if start is not None and end is not None:
        start, end = int(start), int(end)
        anchor = row.get("anchor_frame")
        clip.update(
            start=start,
            end=end,
            anchor=int(anchor) if anchor is not None and start <= int(anchor) < end else start,
            label=row.get("segment_label") or f"{Path(row['path']).stem} · {start}",
        )
        if row.get("segment_id"):
            clip["segment_id"] = row["segment_id"]
    return clip


def _selected_result_clips(window):
    model = window.tbl.model()
    indexes = sorted(window.tbl.selectionModel().selectedRows(), key=lambda index: index.row())
    rows = [model.rows[index.row()] for index in indexes if 0 <= index.row() < len(model.rows)]
    if not rows:
        return []
    current = getattr(window, "_audition", None).current_take() if getattr(window, "_audition", None) else None
    if current and len(rows) == 1 and normalize_path(rows[0]["path"]) == normalize_path(current["path"]):
        return [current]
    return [_row_clip(window, row) for row in rows]


def _clip_label(item):
    bounds = f"{item['start']}–{item['end']} fr"
    return f"{item.get('label') or Path(item['path']).stem}  ·  {bounds}"


def _recipe_items(recipe):
    result = []
    for item in recipe["items"]:
        copy = dict(item)
        copy.pop("version", None)
        result.append(copy)
    return result


def _preflight_versions(items, recipe):
    """Return items without stale version fields plus indexes that changed."""
    clean = []
    changed = []
    for index, item in enumerate(items):
        copy = dict(item)
        expected = copy.pop("create_source_version", None)
        copy.pop("version", None)
        try:
            stat, _ = inspect_source(copy)
            current = list(SourceIdentity.from_stat(stat))
            if expected is not None and list(expected) != current:
                changed.append(index)
        except (OSError, ValueError, RuntimeError):
            changed.append(index)
        clean.append(copy)
    return clean, changed


def _prepare_recipe(window, recipe, parent):
    from .layers import Layers, _prepare

    items = _recipe_items(recipe)
    items, changed = _preflight_versions(items, recipe)
    result = run_job(parent, tr("Prepare Create layers"), lambda worker: _prepare(items, window._settings.get("random_ranges"), worker))
    if not result:
        return
    preset, issues = result
    preset.update(
        seed=int(recipe["seed"]), count=int(recipe["count"]), mode=recipe["mode"],
        unique=bool(recipe["unique"]), duration=int(recipe["duration"]), alignment=None,
    )
    for index, item in enumerate(preset["layers"]):
        item["pool"] = dict(recipe["pools"][index])
        if index in changed:
            item["version"] = None
            issues.append(tr("L{0} · source changed or offline", index + 1))
    dialog = Layers(window, recipe["name"], preset, parent=parent)
    try:
        if issues:
            dialog.message.setText("  ·  ".join(dict.fromkeys(issues)))
        dialog.exec()
    finally:
        dialog.shutdown()
        dialog.deleteLater()


class CreateDialog(QDialog):
    def __init__(self, window, items, parent=None, recipe=None, use_search=None):
        super().__init__(parent or window)
        self.window = window
        self.items = [dict(item) for item in items]
        self.saved_recipe = recipe
        self.search_pool = _pool_for_search(window)
        default_search = use_search if use_search is not None else not any("id" in item for item in self.items)
        self.setWindowTitle(tr("Create layers"))
        self.resize(720, 520)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*([theme.INSET] * 4))
        layout.setSpacing(theme.GAP)
        form = QFormLayout()
        self.name = QLineEdit(recipe.get("name", tr("Create")) if recipe else tr("Create · {0}", self.items[0].get('label', tr('Sound'))))
        self.count = numeric(1, 128)
        self.seed = numeric(0, 2**31 - 1)
        self.mode = QComboBox()
        add_options(self.mode, MODES)
        self.unique = QCheckBox(tr("Skip similar"))
        self.use_search = QCheckBox(tr("Bind each layer to the current search"))
        self.use_search.setEnabled(self.search_pool is not None)
        self.use_search.setChecked(bool(self.search_pool) and default_search and not recipe)
        if recipe:
            self.count.setValue(int(recipe.get("count", 8)))
            self.seed.setValue(int(recipe.get("seed", 1)))
            self.mode.setCurrentIndex(self.mode.findData(recipe.get("mode", MODES[3])))
            self.unique.setChecked(bool(recipe.get("unique", True)))
            self.use_search.setChecked(any(p.get("kind") == "Same query" for p in recipe.get("pools", ())))
        else:
            self.count.setValue(8)
            self.seed.setValue(1)
            self.mode.setCurrentIndex(self.mode.findData(MODES[3] if self.search_pool else MODES[1]))
            self.unique.setChecked(True)
        for label, control in ((tr("Name"), self.name), (tr("Variations"), self.count), (tr("Seed"), self.seed), (tr("Mode"), self.mode)):
            form.addRow(label, control)
        layout.addLayout(form)
        layout.addWidget(self.use_search)
        self.table = QTableWidget(len(self.items), 3)
        self.table.setHorizontalHeaderLabels((tr("Layer"), tr("Seed clip"), tr("Pool")))
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(theme.ROW)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setMinimumHeight(132)
        describe(self.table, tr("CREATE source layers · fixed source clips are kept as the initial scene"))
        layout.addWidget(self.table, 1)
        self.message = QLabel()
        self.message.setObjectName("secondary")
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        buttons = QHBoxLayout()
        buttons.addStretch()
        self.save = action(tr("Save recipe"), self.save_recipe)
        self.build = action(tr("Build layers"), self.accept)
        self.build.setDefault(True)
        cancel = action(tr("Cancel"), self.reject)
        buttons.addWidget(self.save)
        buttons.addWidget(self.build)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        self.use_search.toggled.connect(self.refresh)
        self.mode.currentTextChanged.connect(self.refresh)
        self.refresh()

    def _pools(self):
        if self.use_search.isChecked() and self.search_pool:
            return [dict(self.search_pool) for _ in self.items]
        return [dict(kind="Same file Take", duration=0, level=0, text="") for _ in self.items]

    def refresh(self, *_):
        pools = self._pools()
        for row, item in enumerate(self.items):
            values = (str(row + 1), _clip_label(item), tr(pools[row]["kind"]))
            for column, text in enumerate(values):
                cell = QTableWidgetItem(text)
                cell.setToolTip(item["path"])
                self.table.setItem(row, column, cell)
        if self.use_search.isChecked() and self.search_pool:
            self.message.setText(tr("Current query, library scope, filters and favorites are captured when you save or build."))
        else:
            self.message.setText(tr("The initial clips stay fixed. Layer variations use other detected Takes in the same source file."))

    def values(self):
        pools = self._pools()
        versions = []
        for item in self.items:
            if item.get("create_source_version") is not None:
                versions.append(item["create_source_version"])
                continue
            try:
                versions.append(list(SourceIdentity.from_stat(Path(item["path"]).stat())))
            except OSError:
                versions.append(None)
        items = [dict(item, create_source_version=version) for item, version in zip(self.items, versions, strict=True)]
        return make_recipe(
            self.name.text(), items, pools, count=self.count.value(), seed=self.seed.value(),
            mode=self.mode.currentData(), unique=self.unique.isChecked(),
            query=self.search_pool if self.use_search.isChecked() else None,
        )

    def save_recipe(self):
        try:
            recipe = self.values()
            self.window.studio.save_create_recipe(recipe["name"], recipe)
            self.saved_recipe = recipe
            self.message.setText(tr("Create recipe saved."))
        except (ValueError, sqlite3.Error) as exc:
            self.message.setText(str(exc))


def open_create(window, items=(), parent=None, recipe=None, use_search=None):
    parent = parent or window
    if recipe is not None:
        try:
            recipe = validate_recipe(recipe)
        except ValueError as exc:
            window.statusBar().showMessage(str(exc), 5000)
            return
        items = _recipe_items(recipe)
    else:
        items = list(items)
    if not MIN_LAYERS <= len(items) <= MAX_LAYERS:
        window.statusBar().showMessage(tr("Choose {0} to {1} source clips for Create.", MIN_LAYERS, MAX_LAYERS), 5000)
        return
    dialog = CreateDialog(window, items, parent, recipe, use_search)
    try:
        if dialog.exec():
            _prepare_recipe(window, dialog.values(), parent)
    finally:
        dialog.deleteLater()


def open_create_from_table(window, parent=None):
    open_create(window, _selected_result_clips(window), parent, use_search=True)


def open_saved_create(window, parent=None):
    rows = [(f"{name}   {created} UTC  #{key}", key) for key, name, created in window.studio.create_recipes()]
    key = Picker(parent or window, tr("Open Create recipe"), rows).choice()
    if key:
        try:
            recipe = window.studio.load_create_recipe(key)
        except (ValueError, sqlite3.Error) as exc:
            window.statusBar().showMessage(str(exc), 5000)
            return
        open_create(window, recipe=recipe, parent=parent or window)


def create_actions(menu, window, items=(), parent=None):
    from .creation import can_import, open_compound, open_variation

    items = list(items)
    if len(items) == 1 and items[0].get("compound"):
        menu.addAction(menu_icon("layers"), tr("Edit compound Clip…"), lambda: open_compound(window, items[0], parent))
    create = menu.addAction(menu_icon("variation"), tr("Make variations…"))
    create.setEnabled(can_import(window, len(items)))
    minimum = 1 if can_import(window, 1) else MIN_LAYERS
    create.setToolTip(tr("Choose {0} to {1} source clips", minimum, MAX_LAYERS))
    create.triggered.connect(lambda: open_variation(window, items, parent))
    recipe = menu.addAction(menu_icon("create"), tr("Create layers from selection…"), lambda: open_create(window, items, parent))
    recipe.setEnabled(MIN_LAYERS <= len(items) <= MAX_LAYERS)
    saved = menu.addAction(menu_icon("folder_open"), tr("Open Create recipe…"))
    saved.setEnabled(bool(window.studio.create_recipes()))
    saved.triggered.connect(lambda: open_saved_create(window, parent))
