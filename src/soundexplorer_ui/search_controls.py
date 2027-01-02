"""Search constraints and inline result feedback."""

import re
from dataclasses import asdict

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from soundexplorer_core.search_language import SYNONYMS, interpret, translate
from soundexplorer_core.storage import AUDIO_RANGES, AudioFilters

from .controls import ElidedLabel
from .i18n import tr
from .results import format_channels
from .search_help import add_search_help
from .studio_controls import DragDoubleSpinBox, DragSpinBox


def describe_filters(filters, marked=False):
    parts = []
    if filters.folder_only:
        parts.append(tr("This folder only"))
    if marked:
        parts.append(tr("Marked"))
    if filters.category:
        parts.append(filters.category)
    low, high = filters.min_seconds, filters.max_seconds
    if high and low:
        parts.append(f"{low:g}–{high:g} s")
    elif high:
        parts.append(tr("Up to {0:g} s", high))
    elif low:
        parts.append(tr("From {0:g} s", low))
    if filters.channels:
        parts.append(format_channels(filters.channels))
    for key in ("fmt", "library", "subcategory", "cateid", "keywords"):
        if value := getattr(filters, key):
            parts.append(value)
    if filters.exclude:
        parts.append(tr("Exclude ") + filters.exclude)
    if filters.match != "prefix":
        parts.append(tr(filters.match.title()))
    if filters.any_term:
        parts.append(tr("Any term"))
    if filters.synonyms:
        parts.append(tr("Synonyms"))
    if filters.relevance:
        parts.append(tr("Relevance"))
    if filters.natural:
        parts.append(tr("Natural language"))
    elif filters.translate:
        parts.append(tr("Translate"))
    for key, bounds in AUDIO_RANGES.items():
        low, high = getattr(filters, key)
        if (low, high) != bounds:
            label = "RMS" if key == "rms" else key.replace("_", " ").title()
            parts.append(f"{tr(label)} {low:g}–{high:g}")
    return "  ·  ".join(parts)


class FilterDialog(QDialog):
    def __init__(self, filters, parent):
        super().__init__(parent)
        self.setWindowTitle(tr("Advanced search"))
        self.resize(860, 590)
        self.settings = parent._settings
        self.ucs = parent.ucs_mgr
        self.presets = dict(self.settings.get("filter_presets", {}))
        self.recent = list(self.settings.get("recent_filters", []))
        self.token = None
        self.taxonomy = []
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        saved = QHBoxLayout()
        self.preset = QComboBox()
        self.preset.setAccessibleName(tr("Saved filters"))
        self.history = QComboBox()
        self.history.setAccessibleName(tr("Recent filters"))
        for combo in (self.preset, self.history):
            combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            saved.addWidget(combo, 1)
            combo.activated.connect(lambda i, box=combo: self.load_snapshot(box.itemData(i)))
        save = QPushButton(tr("Save preset…"))
        save.clicked.connect(self.save_preset)
        saved.addWidget(save)
        self.refresh_saved()
        layout.addLayout(saved)

        search = QHBoxLayout()
        self.query = QLineEdit(parent.inp.text())
        self.query.setAccessibleName(tr("Query"))
        add_search_help(self.query)
        self.query.setPlaceholderText('bodyarmor m   |   "metal impact" -glass')
        self.query.setToolTip('dur:<2s  sr:>=96k  channels:mono  bits:24  tag:steel  cat:METAL  -path:"old takes"')
        search.addWidget(self.query, 1)
        convert = QPushButton(tr("Translate"))
        convert.setToolTip(tr("Translate common sound terms between Chinese and English offline"))
        convert.clicked.connect(self.translate_query)
        search.addWidget(convert)
        layout.addLayout(search)
        options = QHBoxLayout()
        self.mode = QComboBox()
        self.mode.setAccessibleName(tr("Match mode"))
        for value, label in (("prefix", tr("Prefix")), ("exact", tr("Exact words")), ("fuzzy", tr("Fuzzy"))):
            self.mode.addItem(label, value)
        self.logic = QComboBox()
        self.logic.setAccessibleName(tr("Combine terms"))
        self.logic.addItems([tr("All terms (AND)"), tr("Any term (OR)")])
        self.natural = QCheckBox(tr("Natural language"))
        self.natural.setToolTip(tr("Try ‘stereo metal under 2 seconds’ or ‘2 秒以内的立体声金属撞击’"))
        self.translate = QCheckBox(tr("Chinese to English"))
        self.translate.setToolTip(tr("Translate common sound terms offline while searching"))
        for widget in (self.mode, self.logic, self.natural, self.translate):
            options.addWidget(widget)
        layout.addLayout(options)
        ranking = QHBoxLayout()
        self.relevance = QCheckBox(tr("Sort by relevance"))
        self.synonyms = QCheckBox(tr("Expand synonyms"))
        self.lexicon = tuple(self.settings.get("lexicon", SYNONYMS))
        edit = QPushButton(tr("Edit synonyms…"))
        edit.clicked.connect(self.edit_synonyms)
        ranking.addWidget(self.relevance)
        ranking.addWidget(self.synonyms)
        ranking.addWidget(edit)
        ranking.addStretch()
        layout.addLayout(ranking)

        groups = QHBoxLayout()
        layout.addLayout(groups)
        metadata = QGroupBox(tr("Source and tags"))
        groups.addWidget(metadata, 1)
        form = QFormLayout(metadata)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.facets = {}
        for key, label in (
            ("library", tr("Library")),
            ("category", tr("Category")),
            ("subcategory", tr("Subcategory")),
            ("cateid", "UCS CatID"),
            ("fmt", tr("Format")),
        ):
            combo = QComboBox()
            combo.setAccessibleName(label)
            combo.setEditable(True)
            combo.setInsertPolicy(QComboBox.NoInsert)
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            combo.lineEdit().setPlaceholderText(tr("Any"))
            self.facets[key] = combo
            form.addRow(label, combo)
        self.category = self.facets["category"]
        self.category.activated.connect(self.link_category)
        self.facets["subcategory"].activated.connect(self.link_id)
        self.facets["cateid"].activated.connect(self.link_subcategory)
        self.keywords = QLineEdit()
        self.keywords.setPlaceholderText("metal clink, armor")
        self.keywords.setClearButtonEnabled(True)
        self.tags = QComboBox()
        self.tags.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.tags.addItem(tr("Add keyword…"))
        self.tags.activated.connect(self.add_tag)
        self.exclude = QLineEdit()
        self.exclude.setPlaceholderText("glass, wood")
        self.exclude.setClearButtonEnabled(True)
        form.addRow(tr("Keywords"), self.keywords)
        form.addRow("", self.tags)
        form.addRow(tr("Exclude (NOT)"), self.exclude)

        ranges = QTabWidget()
        groups.addWidget(ranges, 1)
        audio = QWidget()
        ranges.addTab(audio, tr("Audio properties"))
        grid = QGridLayout(audio)
        self.channels = DragSpinBox()
        self.channels.setAccessibleName(tr("Channels"))
        self.channels.setRange(0, 256)
        self.channels.setSpecialValueText(tr("Any"))
        grid.addWidget(QLabel(tr("Channels")), 0, 0)
        grid.addWidget(self.channels, 0, 1, 1, 2)
        grid.addWidget(QLabel(tr("Minimum")), 1, 1)
        grid.addWidget(QLabel(tr("Maximum")), 1, 2)
        self.ranges = {}
        units = {"duration": tr("Duration · s"), "rms": "RMS · dBFS", "rate": tr("Sample rate · Hz"),
                 "integrated_lufs": tr("Integrated · LUFS"), "true_peak": tr("True peak · dBTP"),
                 "transient_density": tr("Transients / s"), "crest_factor": tr("Crest · dB"),
                 "spectral_rolloff": tr("Rolloff · Hz"), "spectral_flatness": tr("Flatness"),
                 "zero_crossing_rate": tr("Zero crossings")}
        for row, (key, bounds) in enumerate({"duration": (0, 86400), **AUDIO_RANGES}.items(), 2):
            if key == "integrated_lufs":
                page = QWidget()
                ranges.addTab(page, tr("Acoustic range"))
                grid = QGridLayout(page)
                grid.addWidget(QLabel(tr("Minimum")), 0, 1)
                grid.addWidget(QLabel(tr("Maximum")), 0, 2)
            title = units.get(key, tr(key.title()) + " · %")
            grid.addWidget(QLabel(title), row, 0)
            pair = (DragDoubleSpinBox(), DragDoubleSpinBox())
            self.ranges[key] = pair
            for col, field in enumerate(pair, 1):
                field.setAccessibleName((tr("Minimum ") if col == 1 else tr("Maximum ")) + key)
                field.setDecimals(3 if key in ("duration", "spectral_flatness", "zero_crossing_rate") else 1)
                if key in ("rate", "spectral_rolloff"):
                    field.setDecimals(0)
                field.setRange(*bounds)
                field.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
                if key == "duration":
                    field.setSpecialValueText(tr("Any"))
                grid.addWidget(field, row, col)
                grid.setColumnStretch(col, 1)
        self.lower, self.upper = self.ranges["duration"]
        self.preview = ElidedLabel()
        self.preview.setTextFormat(Qt.PlainText)
        self.preview.setObjectName("secondary")
        layout.addWidget(self.preview)
        self.warning = QLabel(tr("Maximum must be at least the minimum."))
        self.warning.setObjectName("warning")
        self.warning.hide()
        layout.addWidget(self.warning)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Reset | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText(tr("Apply"))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.buttons.button(QDialogButtonBox.Reset).clicked.connect(self.reset)
        layout.addWidget(self.buttons)
        self.load_values(filters)
        for field in self.findChildren(DragDoubleSpinBox) + [self.channels]:
            field.valueChanged.connect(self.validate)
        for field in (self.query, self.keywords, self.exclude):
            field.textChanged.connect(self.validate)
        for field in (*self.facets.values(), self.mode, self.logic):
            field.currentTextChanged.connect(self.validate)
        self.natural.toggled.connect(self.validate)
        self.translate.toggled.connect(self.validate)
        self.synonyms.toggled.connect(self.validate)
        self.relevance.toggled.connect(self.validate)
        self.validate()

    def edit_synonyms(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("Synonyms"))
        dialog.resize(510, 330)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(tr("One group per line, separated by commas")))
        editor = QPlainTextEdit("\n".join(self.lexicon))
        layout.addWidget(editor)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.RestoreDefaults | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.RestoreDefaults).clicked.connect(lambda: editor.setPlainText("\n".join(SYNONYMS)))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec():
            self.lexicon = tuple(line.strip() for line in editor.toPlainText().splitlines() if line.strip())
            self.synonyms.setChecked(True)
        dialog.deleteLater()

    def translate_query(self):
        text = self.query.text()
        result = translate(text, reverse=not re.search("[一-鿿]", text))
        if result == text:
            self.preview.setText(tr("No matching terms in the offline sound dictionary"))
            return
        self.query.setText(" ".join(result.split()))

    def refresh_saved(self):
        self.preset.clear()
        self.preset.addItem(tr("Saved presets"))
        for name, item in self.presets.items():
            self.preset.addItem(name, item)
        self.history.clear()
        self.history.addItem(tr("Recent filters"))
        for item in self.recent:
            summary = describe_filters(AudioFilters.restore(item["filters"]))
            self.history.addItem("  ·  ".join(filter(None, (item["query"], summary))), item)

    def snapshot(self):
        return {"query": self.query.text().strip(), "filters": asdict(self.values())}

    def save_preset(self):
        name, ok = QInputDialog.getText(self, tr("Save search preset"), tr("Preset name"))
        if ok and name.strip():
            self.presets[name.strip()] = self.snapshot()
            self.settings["filter_presets"] = self.presets
            self.refresh_saved()
            self.preset.setCurrentText(name.strip())

    def accept(self):
        if self.synonyms.isChecked():
            self.settings["lexicon"] = list(self.lexicon)
        item = self.snapshot()
        if item["query"] or self.values() != AudioFilters():
            self.settings["recent_filters"] = [item] + [
                r
                for r in self.recent
                if r["query"] != item["query"] or AudioFilters.restore(r["filters"]) != self.values()
            ][:11]
        super().accept()

    def load_snapshot(self, item):
        if item:
            self.query.setText(item["query"])
            self.load_values(AudioFilters.restore(item["filters"]))

    def load_values(self, filters):
        self.loaded_filters = filters
        self.mode.setCurrentIndex(self.mode.findData(filters.match))
        self.logic.setCurrentIndex(int(filters.any_term))
        self.natural.setChecked(filters.natural)
        self.relevance.setChecked(filters.relevance)
        self.synonyms.setChecked(filters.synonyms)
        if filters.synonyms:
            self.lexicon = filters.lexicon
        self.translate.setChecked(filters.translate)
        for key, field in self.facets.items():
            field.setEditText(getattr(filters, key))
        self.populate_ucs()
        self.keywords.setText(filters.keywords)
        self.exclude.setText(filters.exclude)
        self.channels.setValue(filters.channels)
        self.lower.setValue(filters.min_seconds)
        self.upper.setValue(filters.max_seconds)
        for key in AUDIO_RANGES:
            for field, value in zip(self.ranges[key], getattr(filters, key)):
                field.setValue(value)

    def load_categories(self, token, names):
        if token == self.token:
            self.load_facets(token, {"category": names})

    def load_facets(self, token, data):
        if token != self.token:
            return
        for key, values in data.items():
            if key == "taxonomy":
                self.taxonomy = values
                self.populate_ucs()
                continue
            if key == "tags":
                self.tags.addItems(sorted(values, key=str.casefold))
                continue
            combo = self.facets[key]
            text = combo.currentText()
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItems(["", *sorted(values, key=str.casefold)])
                combo.setEditText(text)

    def populate_ucs(self):
        category = self.category.currentText().strip()
        pairs = [
            (sub, code) for cat, sub, code in self.taxonomy if not category or cat.casefold() == category.casefold()
        ]
        if category and not pairs:
            pairs = self.ucs.subcategories(category.upper())
        for key, column in (("subcategory", 0), ("cateid", 1)):
            combo = self.facets[key]
            text = combo.currentText()
            choices = {pair[column] for pair in pairs if pair[column]}
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItems(["", *sorted(choices, key=str.casefold)])
                combo.setEditText(text)

    def link_category(self):
        for key in ("subcategory", "cateid"):
            self.facets[key].setEditText("")
        self.populate_ucs()

    def link_id(self):
        name = self.facets["subcategory"].currentText().casefold()
        category = self.category.currentText().casefold()
        matches = [
            (cat, code)
            for cat, sub, code in self.taxonomy
            if name and sub.casefold() == name and (not category or cat.casefold() == category)
        ]
        if not matches and category:
            matches = [
                (self.category.currentText(), code)
                for sub, code in self.ucs.subcategories(category.upper())
                if sub.casefold() == name
            ]
        self.facets["cateid"].setEditText(matches[0][1] if len(matches) == 1 else "")
        if len(matches) == 1 and not category:
            self.category.setEditText(matches[0][0])
            self.populate_ucs()

    def link_subcategory(self):
        code = self.facets["cateid"].currentText().casefold()
        if not code:
            return
        matches = [(cat, sub) for cat, sub, catid in self.taxonomy if catid.casefold() == code]
        if not matches:
            matches = [
                (cat, sub)
                for cat in self.ucs.categories()
                for sub, catid in self.ucs.subcategories(cat)
                if catid.casefold() == code
            ]
        if len(matches) == 1:
            category, sub = matches[0]
            self.category.setEditText(category)
            self.facets["subcategory"].setEditText(sub)
            self.populate_ucs()

    def add_tag(self, index):
        if index:
            terms = [tag.strip() for tag in self.keywords.text().split(",") if tag.strip()]
            tag = self.tags.itemText(index)
            if tag not in terms:
                self.keywords.setText(", ".join([*terms, tag]))
            self.tags.setCurrentIndex(0)

    def validate(self):
        invalid = any(
            high.value() < low.value() and (key != "duration" or high.value() != 0)
            for key, (low, high) in self.ranges.items()
        )
        self.warning.setVisible(invalid)
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(not invalid)
        text, filters = interpret(self.query.text(), self.values())
        summary = "  ·  ".join(filter(None, (text, describe_filters(filters))))
        self.preview.setText(summary)
        self.preview.setToolTip(summary)

    def reset(self):
        self.preset.setCurrentIndex(0)
        self.history.setCurrentIndex(0)
        self.query.clear()
        self.load_values(AudioFilters())

    def values(self):
        fields = {key: combo.currentText().strip() for key, combo in self.facets.items()}
        keep_codes = all(
            fields[key] == getattr(self.loaded_filters, key) for key in ("category", "subcategory", "cateid")
        )
        return AudioFilters(
            **fields,
            folder_only=self.loaded_filters.folder_only,
            ucs_codes=self.loaded_filters.ucs_codes if keep_codes else (),
            min_seconds=self.lower.value(),
            max_seconds=self.upper.value(),
            channels=self.channels.value(),
            keywords=self.keywords.text().strip(),
            exclude=self.exclude.text().strip(),
            match=self.mode.currentData(),
            any_term=bool(self.logic.currentIndex()),
            natural=self.natural.isChecked(),
            translate=self.translate.isChecked(),
            relevance=self.relevance.isChecked(),
            synonyms=self.synonyms.isChecked(),
            lexicon=self.lexicon if self.synonyms.isChecked() else SYNONYMS,
            **{key: tuple(field.value() for field in self.ranges[key]) for key in AUDIO_RANGES},
        )


class SearchNotice(QWidget):
    def __init__(self):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 0, 0)
        self.label = ElidedLabel()
        layout.addWidget(self.label, 1)
        self.action = QPushButton()
        layout.addWidget(self.action)
        self.action.clicked.connect(self.invoke)
        self.hide()

    def display(self, message, command, callback):
        if self.action.objectName() == "primary":
            self.label.setMinimumWidth(min(210, self.label.fontMetrics().horizontalAdvance(message) + 4))
        self.label.setText(message)
        self.action.setText(command)
        self.action.setAccessibleName(command)
        self._callback = callback
        self.show()
        self.action.setVisible(bool(command))

    def invoke(self):
        if self._callback:
            self._callback()
