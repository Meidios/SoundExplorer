"""Preview a per-file metadata patch before writing the selected originals."""
import csv
import os
import re
from pathlib import Path

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from soundexplorer_core.metadata import MetadataPatch, read_audio_metadata
from soundexplorer_core.source_identity import SourceIdentity, normalize_path

from .batch import run_job
from .file_tasks import apply_metadata
from .i18n import add_options, tr
from .panels import METADATA_FIELDS

KEYS = tuple(key for key, _ in METADATA_FIELDS)


def read_csv(path):
    values = {}
    with open(path, newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        if not reader.fieldnames or "path" not in reader.fieldnames or not set(KEYS).intersection(reader.fieldnames):
            raise ValueError(tr("CSV requires path and one or more metadata columns."))
        for item in reader:
            if not item["path"] or None in item or None in item.values():
                raise ValueError(tr("Invalid CSV row {0}.", reader.line_num))
            key = normalize_path(item["path"])
            if key in values:
                raise ValueError(tr("Duplicate path in row {0}.", reader.line_num))
            values[key] = {k: item[k] for k in KEYS if k in item}
    return values


def metadata_plan(paths, mode, key, pattern, value, csv_path, job):
    records = []
    changes = {}
    diff = []
    lookup = read_csv(csv_path) if mode == "Import CSV" else {}
    expression = re.compile(pattern) if mode in ("Regex", "Parse filename") else None
    if mode in ("Find and replace", "Regex", "Remove", "Append", "Parse filename") and not pattern:
        raise ValueError(tr("Enter text or a pattern."))
    for i, path in enumerate(paths):
        job.check()
        job.progress.emit(i, len(paths), os.path.basename(path))
        if mode == "Import CSV" and normalize_path(path) not in lookup:
            continue
        stat = os.stat(path)
        tags = read_audio_metadata(path)
        before = {k: getattr(tags, MetadataPatch.field_name(k)) for k in KEYS}
        records.append(dict(path=path, **before))
        current = before[key]
        if mode == "Import CSV":
            patch = lookup[normalize_path(path)]
        elif mode == "Export CSV":
            continue
        elif mode == "Parse filename":
            match = expression.search(Path(path).stem)
            if not match:
                continue
            patch = match.groupdict() or {key: match.expand(value) if value else match[0]}
            if unknown := set(patch).difference(KEYS):
                raise ValueError(tr("Unknown fields · ") + ", ".join(sorted(unknown)))
        elif mode == "Regex":
            patch = {key: expression.sub(value, current)}
        elif mode == "Find and replace":
            patch = {key: current.replace(pattern, value)}
        elif key == "keywords":
            parts = [p.strip() for p in re.split("[,;，；|]", current) if p.strip()]
            terms = [p.strip() for p in re.split("[,;，；|]", pattern) if p.strip()]
            if mode == "Append":
                parts = list(dict.fromkeys(parts + terms))
            else:
                parts = [p for p in parts if p.casefold() not in {t.casefold() for t in terms}]
            patch = {key: ", ".join(parts)}
        elif mode == "Append":
            patch = {key: current + pattern}
        else:
            patch = {key: current.replace(pattern, "")}
        updates = {k: v for k, v in patch.items() if v is not None and v != before[k]}
        if updates:
            changes[path] = (SourceIdentity.from_stat(stat), updates)
            diff.extend((path, k, before[k], v) for k, v in updates.items())
    if mode == "Export CSV":
        with open(csv_path, "x", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=("path", *KEYS))
            writer.writeheader()
            writer.writerows(records)
    return changes, diff


class BatchMetadata(QDialog):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self.setWindowTitle(tr("Batch metadata · Selected originals"))
        self.resize(840, 530)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.mode = QComboBox()
        add_options(self.mode, ["Append", "Remove", "Find and replace", "Regex", "Parse filename", "Import CSV"])
        self.field = QComboBox()
        for key, name in METADATA_FIELDS:
            self.field.addItem(tr(name), key)
        self.pattern = QLineEdit()
        self.value = QLineEdit()
        form.addRow(tr("Action"), self.mode)
        form.addRow(tr("Field"), self.field)
        form.addRow(tr("Text or pattern"), self.pattern)
        form.addRow(tr("Replacement"), self.value)
        self.preview = QTableWidget(0, 4)
        self.preview.setHorizontalHeaderLabels([tr("Path"), tr("Field"), tr("Before"), tr("After")])
        self.preview.setEditTriggers(QTableWidget.NoEditTriggers)
        self.preview.setColumnWidth(0, 230)
        self.preview.setColumnWidth(2, 190)
        self.preview.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.preview)
        self.summary = QLabel()
        layout.addWidget(self.summary)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        export = QPushButton(tr("Export CSV…"))
        export.clicked.connect(lambda: self.plan(True))
        preview = QPushButton(tr("Preview changes"))
        preview.clicked.connect(lambda: self.plan(False))
        self.write = QPushButton(tr("Write changes"))
        self.write.clicked.connect(self.apply)
        buttons.addWidget(export)
        buttons.addStretch()
        buttons.addWidget(preview)
        buttons.addWidget(self.write)
        for combo in (self.mode, self.field):
            combo.currentIndexChanged.connect(self.reset)
        for edit in (self.pattern, self.value):
            edit.textChanged.connect(self.reset)
        self.reset()

    def reset(self):
        self.changes = {}
        self.write.setEnabled(False)
        self.preview.setRowCount(0)
        mode = self.mode.currentData()
        self.field.setEnabled(mode != "Import CSV")
        self.pattern.setEnabled(mode != "Import CSV")
        self.value.setEnabled(mode in ("Find and replace", "Regex", "Parse filename"))
        self.pattern.setPlaceholderText(r"(?P<cateid>[^_]+)_(?P<title>.+)" if mode == "Parse filename" else "")
        self.summary.setText(tr("Match by path. Empty cells clear values.") if mode == "Import CSV" else "")

    def plan(self, export):
        mode = "Export CSV" if export else self.mode.currentData()
        csv_path = ""
        if mode.endswith("CSV"):
            picker = QFileDialog.getSaveFileName if export else QFileDialog.getOpenFileName
            csv_path = picker(self, mode, "", "CSV (*.csv)")[0]
            if not csv_path:
                return
        self.reset()
        args = (tuple(self.editor.file_paths), mode, self.field.currentData(), self.pattern.text(), self.value.text(), csv_path)
        result = run_job(self, mode, lambda worker: metadata_plan(*args, worker))
        if not result:
            return
        self.changes, diff = result
        self.preview.setRowCount(len(diff))
        for i, row in enumerate(diff):
            for j, text in enumerate(row):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.preview.setItem(i, j, item)
        self.summary.setText(csv_path if export else tr("{0:,} fields in {1:,} original files", len(diff), len(self.changes)))
        self.write.setEnabled(bool(self.changes))

    def apply(self):
        if self.changes and apply_metadata(self.editor, {}, changes=self.changes):
            self.accept()
