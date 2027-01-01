import csv as _csv_mod
import hashlib
import json
import urllib.request
from datetime import date
from pathlib import Path
from threading import Thread

from PySide6.QtCore import (
    QObject,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtWidgets import QFileDialog, QInputDialog, QLineEdit, QMenu, QMessageBox

from soundexplorer_core.safety import read_object, write_object
from soundexplorer_services.ucs_catalog import check_catalog, read_catalog

from .i18n import tr

UCS_CACHE_FILE = "ucs_data.json"

# 3.0.2 wrote a copy of its 543-entry factory list on Reset. Only that exact
# snapshot may be upgraded automatically. Keep user imports separate.
LEGACY_DEFAULT = "a570b941417462d2d8bd2b521d5daa4888a70ac24a08ffa657aaead7ff1977a2"


class UCSManager(QObject):
    changed = Signal()

    def __init__(self, cache_dir):
        super().__init__()
        self._dir = Path(cache_dir)
        self._path = self._dir / UCS_CACHE_FILE
        self._custom = {}
        try:
            saved = read_object(self._path)
            if hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest() != LEGACY_DEFAULT:
                self._custom = {
                    cat: [(sub, code) for sub, code in entries if isinstance(sub, str) and isinstance(code, str)]
                    for cat, entries in saved.items()
                }
        except (OSError, ValueError, TypeError, RecursionError):
            pass
        self._reload()
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self._check)
        self._job = None
        self._checked = None

    def _reload(self):
        self.version, rows = read_catalog(self._dir)
        self._data = {}
        self.category_zh = {}
        self.subcategory_zh = {}
        for cat, sub, code, zh, sub_zh in rows:
            self._data.setdefault(cat, []).append((sub, code))
            self.category_zh.setdefault(cat, set()).add(zh)
            self.subcategory_zh[cat, sub] = sub_zh
        for cat, entries in self._custom.items():
            combined = dict(self._data.get(cat, ()))
            combined.update(entries)
            self._data[cat] = list(combined.items())
        self.changed.emit()

    def start_updates(self):
        self._timer.start(5000)

    def stop_updates(self):
        self._timer.stop()

    def _check(self):
        if self._job is not None:
            if self._job.is_alive():
                self._timer.start(1000)
                return
            self._job = None
            if read_catalog(self._dir)[0] != self.version:
                self._reload()
        if self._checked == date.today():
            self._timer.start(3600000)
            return
        self._checked = date.today()
        # Keep network work independent of the window's lifetime.
        self._job = Thread(target=check_catalog, args=(self._dir,), daemon=True, name="UCS catalog")
        self._job.start()
        self._timer.start(1000)

    def _save_custom(self, data):
        write_object(self._path, data)
        self._custom = data
        self._reload()

    def chinese_name(self, cat, sub=""):
        if sub:
            return self.subcategory_zh.get((cat, sub), "").strip()
        return " / ".join(sorted({name.strip() for name in self.category_zh.get(cat, ()) if name.strip()}))

    def label(self, cat, sub=""):
        zh = self.chinese_name(cat, sub)
        return f"{sub or cat}  {zh}".rstrip()

    def categories(self):
        return sorted(self._data.keys())

    def subcategories(self, cat):
        return sorted(self._data.get(cat, []), key=lambda x: x[0])

    def total_entries(self):
        return sum(len(v) for v in self._data.values())

    def download(self, url):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "SoundExplorer/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8-sig", errors="replace")
            data = self._parse_csv(raw)
            if data:
                self._save_custom(data)
                return True, tr("Loaded {0} categories, {1} entries", len(data), sum(map(len, data.values())))
            return False, tr("No valid Category/SubCategory columns found in CSV")
        except Exception as e:
            return False, str(e)

    def import_file(self, filepath):
        try:
            with open(filepath, "r", encoding="utf-8-sig") as f:
                raw = f.read()
            data = self._parse_csv(raw)
            if data:
                self._save_custom(data)
                return True, tr("Imported {0} categories, {1} entries", len(data), sum(map(len, data.values())))
            return False, tr("No valid data found")
        except Exception as e:
            return False, str(e)

    def reset_builtin(self):
        self._save_custom({})

    def _parse_csv(self, raw_text):
        lines = raw_text.strip().splitlines()
        if not lines:
            return {}
        # Auto-detect delimiter
        try:
            dialect = _csv_mod.Sniffer().sniff(lines[0], delimiters=",;\t|")
        except Exception:
            dialect = None
        reader = _csv_mod.DictReader(lines, dialect=dialect) if dialect else _csv_mod.DictReader(lines)
        data = {}
        for row in reader:
            cat = subcat = catid = ""
            for k, v in row.items():
                if not k:
                    continue
                kn = k.strip().lower().replace(" ", "").replace("_", "").replace("-", "")
                vv = (v or "").strip()
                if kn in ("category", "cat", "fxcategory"):
                    cat = vv
                elif kn in ("subcategory", "subcat", "subcategory", "fxsubcategory"):
                    subcat = vv
                elif kn in ("catid", "categoryid", "catecode", "fxcategoryid", "id", "code"):
                    catid = vv
            if cat and subcat:
                entries = data.setdefault(cat, [])
                if not any(s == subcat for s, _ in entries):
                    entries.append((subcat, catid))
        return data


class UCSCatalogMenu(QMenu):
    """Catalog maintenance is independent of file selection and metadata writes."""

    def __init__(self, parent, manager):
        super().__init__(parent)
        self.ucs = manager
        self.aboutToShow.connect(self._update_status)
        self.status = self.addAction("")
        self.status.setEnabled(False)
        self.addSeparator()
        self.addAction(tr("Update from URL"), self._update_from_url)
        self.addAction(tr("Import CSV"), self._import_csv)
        self.addAction(tr("Reset"), self._reset_data)

    def _update_status(self):
        self.status.setText(tr("UCS {0}   ·   {1} categories   ·   {2} entries",
                               self.ucs.version, len(self.ucs.categories()), self.ucs.total_entries()))

    def _update_from_url(self):
        url, ok = QInputDialog.getText(
            self.parentWidget(),
            tr("Update UCS Data from URL"),
            tr("Paste a UCS CSV URL below.\n\n"
            "For the official UCS spreadsheet, visit:\n"
            "  universalcategorysystem.com\n\n"
            "If it's a Google Sheet, append:\n"
            "  /export?format=csv\n"),
            QLineEdit.Normal,
            "",
        )
        if not ok or not url.strip():
            return
        parent = self.parentWidget()
        parent.setCursor(Qt.WaitCursor)
        try:
            success, msg = self.ucs.download(url.strip())
        finally:
            parent.unsetCursor()
        if not success:
            QMessageBox.warning(parent, tr("UCS catalog"), msg)

    def _import_csv(self):
        parent = self.parentWidget()
        fp, _ = QFileDialog.getOpenFileName(parent, tr("Import UCS CSV"), "", tr("CSV files (*.csv);;All files (*)"))
        if fp:
            success, msg = self.ucs.import_file(fp)
            if not success:
                QMessageBox.warning(parent, tr("UCS catalog"), msg)

    def _reset_data(self):
        parent = self.parentWidget()
        if QMessageBox.question(parent, tr("Reset"), tr("Reset UCS data to built-in defaults?")) == QMessageBox.Yes:
            try:
                self.ucs.reset_builtin()
            except OSError:
                QMessageBox.warning(parent, tr("UCS catalog"), tr("Cannot save UCS settings. Check folder permissions and free space."))
