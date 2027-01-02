import json
import re
from collections import OrderedDict, deque
from dataclasses import dataclass

import numpy as np
from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QItemSelection,
    QItemSelectionModel,
    QMimeData,
    QModelIndex,
    QSignalBlocker,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import QAbstractItemView, QApplication, QHeaderView, QTableView, QTableWidgetItem

from soundexplorer_core.processing import Processing
from soundexplorer_core.search_language import alternatives, resolved_terms
from soundexplorer_core.storage import normalize_path
from soundexplorer_services.file_tasks import FileDragCheck
from soundexplorer_services.search import PAGE_SIZE as SEARCH_PAGE_SIZE
from soundexplorer_services.search import RELEASE_BATCH_SIZE, CompactRows, SingleLibrarySources

from .i18n import tr
from .icons import icon

COL_MARK = 0
COL_FILENAME = 1
COL_WAVEFORM = 2
COL_FORMAT = 3
COL_DURATION = 4
COL_RATE = 5
COL_CHANNELS = 6
COL_LOUDNESS = 7
COL_BRIGHTNESS = 8
COL_HARMONICITY = 9
COL_NOISINESS = 10
COL_ARTIST = 11
COL_DESCRIPTION = 12
COL_CATEGORY = 13
COL_SUBCATEGORY = 14
COL_CATEID = 15
COL_LIBRARY = 16
COL_KEYWORDS = 17
COL_RATING = 18
COL_COLOR = 19
COL_PERSONAL = 20
COL_COVER = 21
PERSONAL_COLUMNS = (COL_RATING, COL_COLOR, COL_PERSONAL)

RMS_DESCRIPTION = "RMS in dBFS. Channels are averaged to mono before measurement."

DEFAULT_COL_ORDER = [
    COL_MARK,
    COL_COLOR,
    COL_COVER,
    COL_FILENAME,
    COL_RATING,
    COL_WAVEFORM,
    COL_DESCRIPTION,
    COL_DURATION,
    COL_CATEGORY,
    COL_CHANNELS,
    COL_RATE,
    COL_PERSONAL,
    COL_KEYWORDS,
    COL_LIBRARY,
    COL_SUBCATEGORY,
    COL_CATEID,
    COL_FORMAT,
    COL_ARTIST,
    COL_LOUDNESS,
    COL_BRIGHTNESS,
    COL_HARMONICITY,
    COL_NOISINESS,
]
DEFAULT_HIDDEN = frozenset({
    COL_COVER, COL_SUBCATEGORY, COL_CATEID, COL_FORMAT, COL_ARTIST,
    COL_LOUDNESS, COL_BRIGHTNESS, COL_HARMONICITY, COL_NOISINESS,
})
DEFAULT_COL_WIDTHS = {
    COL_MARK: 30,
    COL_FILENAME: 238,
    COL_WAVEFORM: 112,
    COL_FORMAT: 78,
    COL_DURATION: 88,
    COL_RATE: 94,
    COL_CHANNELS: 90,
    COL_LOUDNESS: 108,
    COL_BRIGHTNESS: 80,
    COL_HARMONICITY: 80,
    COL_NOISINESS: 80,
    COL_ARTIST: 120,
    COL_DESCRIPTION: 188,
    COL_CATEGORY: 100,
    COL_SUBCATEGORY: 100,
    COL_CATEID: 76,
    COL_LIBRARY: 120,
    COL_KEYWORDS: 200,
    COL_RATING: 109,
    COL_COLOR: 64,
    COL_PERSONAL: 164,
    COL_COVER: 108,
}


@dataclass(frozen=True)
class TableSelection:
    paths: tuple[str, ...] = ()
    current: str | None = None
    scroll: int = 0
    # ``paths`` and ``current`` remain real source paths for the rest of the
    # desktop workflow.  Segment rows need a second identity because one path
    # can appear more than once in the result table.
    keys: tuple[str, ...] = ()
    current_key: str | None = None
    reveal: bool = False


def format_duration(seconds):
    ms = round(max(0, seconds) * 1000)
    if ms < 1000:
        return f"{ms} ms"
    if ms < 60000:
        return f"{ms / 1000:.3f} s"
    return f"{ms // 60000:02d}:{(ms // 1000) % 60:02d}"


def format_time(seconds):
    ticks = round(max(0, seconds) * 10)
    return f"{ticks // 600:02d}:{ticks % 600 / 10:04.1f}"


def format_channels(ch):
    if ch == 1:
        return tr("Mono")
    if ch == 2:
        return tr("Stereo")
    return f"{ch} ch" if ch else "—"


SORT_FIELDS = {
    COL_FILENAME: "name",
    COL_FORMAT: "fmt",
    COL_DURATION: "duration",
    COL_RATE: "rate",
    COL_CHANNELS: "channels",
    COL_LOUDNESS: "loudness_rms",
    COL_BRIGHTNESS: "brightness",
    COL_HARMONICITY: "harmonicity",
    COL_NOISINESS: "noisiness",
    COL_ARTIST: "artist",
    COL_DESCRIPTION: "descr",
    COL_CATEGORY: "category",
    COL_SUBCATEGORY: "subcategory",
    COL_CATEID: "cateid",
    COL_LIBRARY: "library",
    COL_KEYWORDS: "keywords",
    COL_RATING: "rating",
    COL_COLOR: "color",
    COL_PERSONAL: "personal",
}


RIGHT_ALIGNED = (COL_DURATION, COL_RATE, COL_CHANNELS, COL_LOUDNESS)
RIGHT_ALIGNMENT = Qt.AlignRight | Qt.AlignVCenter
LEFT_ALIGNMENT = Qt.AlignLeft | Qt.AlignVCenter


class FileTableModel(QAbstractTableModel):
    thumbnailRequested = Signal(object)
    selectAllDeferred = Signal()

    PAGE_SIZE = SEARCH_PAGE_SIZE

    def __init__(self, headers, parent=None):
        super().__init__(parent)
        self.headers = list(headers)
        self.notes = {}
        self.marked_paths = set()
        self.playing_path = ""
        self.rows = []
        self.visible = 0
        self.partial = False
        self.select_all_pending = False
        self.context_press = False
        self._waveform_cache = OrderedDict()
        self._by_path = {}
        self._shared_paths = {}
        self._default_source = None
        self.source_names = {}
        self._sources = {}
        self._pending = {}
        self._in_flight = None
        self._retired = deque()
        self._release_timer = QTimer(self)
        self._release_timer.timeout.connect(self._release_rows)
        self._batch_timer = QTimer(self)
        self._batch_timer.setSingleShot(True)
        self._batch_timer.setInterval(4)
        self._batch_timer.timeout.connect(self._request_batch)

    def retain_pending(self, first, last):
        # A partial scroll may leave rows on screen without repainting them.
        if not self._pending:
            return
        self._pending = {
            key: path
            for key, path in self._pending.items()
            if any(first <= pos <= last for pos in self._positions_for_path(key))
        }
        if not self._pending:
            self._batch_timer.stop()

    def cancel_thumbnails(self):
        self._batch_timer.stop()
        self._pending.clear()
        self._in_flight = None

    def _request_batch(self):
        if self._in_flight is not None:
            return
        batch = {}
        for key, path in self._pending.items():
            batch.setdefault(self.source_for(path) or self._default_source, []).append(path)
        if batch:
            # Keep subsequent paints in _pending where scrolling can prune them.
            self._in_flight = self._pending
            self._pending = {}
            self.thumbnailRequested.emit(batch)

    def accept_thumbnails(self, images):
        # A selection restore can reset the table within the same search generation.
        # The service returns a key even for missing peaks. An older partial batch
        # must not release a newer request covering different paths.
        if self._in_flight is None or not self._in_flight.keys() <= images.keys():
            return
        requested, self._in_flight = self._in_flight, None
        for key, image in images.items():
            positions = self._positions_for_path(key)
            if not positions or key not in requested:
                continue
            self._waveform_cache[key] = image
            for pos in positions:
                if pos < self.visible:
                    idx = self.index(pos, COL_WAVEFORM)
                    self.dataChanged.emit(idx, idx)
        while len(self._waveform_cache) > 2048:
            self._waveform_cache.popitem(last=False)
        if self._pending and not self._batch_timer.isActive():
            self._batch_timer.start()

    def _release_rows(self):
        self._retired.popleft()
        if not self._retired:
            self._release_timer.stop()

    def set_rows(self, rows, *, positions=None, sources=None, keep_thumbnails=False):
        # Destroying large rows and the path index in one reset stalls Qt. Keep short-lived
        # slices, without changing a list also owned by a search result.
        if len(self.rows) >= 20000 and rows is not self.rows:
            self._retired.append(self._by_path)
            if self._sources:
                self._retired.append(self._sources)
            if isinstance(self.rows, CompactRows):
                self._retired.extend(self.rows.release_batches(RELEASE_BATCH_SIZE))
            else:
                self._retired.extend(
                    self.rows[i : i + RELEASE_BATCH_SIZE] for i in range(0, len(self.rows), RELEASE_BATCH_SIZE)
                )
            self._release_timer.start(0)
        self.beginResetModel()
        self.partial = self.select_all_pending = False
        self.cancel_thumbnails()
        self._set_sources(sources)
        self.rows = rows if positions is not None else list(rows)
        if positions is None:
            self._reindex()
        else:
            self._install_positions(positions)
        self.visible = min(len(self.rows), self.PAGE_SIZE)
        if not keep_thumbnails:
            self._waveform_cache.clear()
        self.endResetModel()

    def complete_page(self, result):
        # The prefix is unchanged. Keep selection, persistent indices and loaded thumbnails.
        self.rows = result.rows
        self.partial = False
        self._install_positions(result.positions)
        self._set_sources(result.sources)
        self.expose(self.visible + self.PAGE_SIZE)

    def _install_positions(self, positions):
        # Ordinary results already carry a normalized path index from the
        # search worker. Do not expand a compact snapshot on the GUI thread.
        self._by_path = positions
        self._shared_paths = {}
        if not isinstance(self.rows, CompactRows):
            for i, row in enumerate(self.rows):
                if row.get("segment_id"):
                    self._shared_paths.setdefault(normalize_path(row["path"]), []).append(i)

    def _reindex(self):
        self._by_path = {}
        self._shared_paths = {}
        for i, row in enumerate(self.rows):
            self._index_row(self.row_key(row), row, i)

    @staticmethod
    def row_key(row):
        return row.get("segment_id") or normalize_path(row["path"])

    def _index_row(self, key, row, pos):
        # Only segments and duplicate rows need a second, one-to-many index.
        path = normalize_path(row["path"]) if row.get("segment_id") else key
        if key != path or path in self._shared_paths or path in self._by_path:
            if path not in self._shared_paths:
                self._shared_paths[path] = [self._by_path[path]] if path in self._by_path else []
            self._shared_paths[path].append(pos)
        self._by_path[key] = pos

    def _positions_for_path(self, key):
        if key in self._shared_paths:
            return self._shared_paths[key]
        pos = self._by_path.get(key)
        return () if pos is None else (pos,)

    def _set_sources(self, sources):
        if isinstance(sources, SingleLibrarySources):
            self._default_source = sources.library
            self._sources = {}
        else:
            self._default_source = None
            self._sources = sources or {}

    def source_for_row(self, row):
        key = self.row_key(row)
        if key in self._sources:
            return self._sources[key]
        path_key = normalize_path(row["path"])
        return self._sources.get(path_key, self._default_source)

    def source_for_key(self, key):
        if not key:
            return None
        position = self.position(key)
        if position is None:
            return None
        return self.source_for_row(self.rows[position])

    def source_for(self, path):
        return self.source_for_key(path)

    def position(self, path):
        if not path:
            return None
        if path in self._by_path:
            return self._by_path[path]
        positions = self._positions_for_path(normalize_path(path))
        return positions[0] if positions else None

    def path_positions(self):
        # A worker can match paths without expanding the compact result pages.
        return self._by_path.copy()

    def expose(self, count):
        count = min(len(self.rows), count)
        if count > self.visible:
            self.beginInsertRows(QModelIndex(), self.visible, count - 1)
            self.visible = count
            self.endInsertRows()

    def update_path(self, path, row):
        return bool(self.update_rows([(path, row)]))

    def merge_batch(self, result):
        # New scan hits appear progressively. The terminal scan query restores global ordering.
        rows_before = len(self.rows)
        existing = []
        for key, pos in result.positions.items():
            row = result.rows[pos]
            if key in self._by_path:
                existing.append((row["path"], row))
            else:
                self._index_row(key, row, len(self.rows))
                self.rows.append(row)
            source = result.sources[key]
            if source == self._default_source:
                self._sources.pop(key, None)
            else:
                self._sources[key] = source
        # Replacements keep the same identity and position. Only newly
        # appended rows above can change the path index.
        self.update_rows(existing)
        if rows_before == self.visible:
            self.expose(self.visible + self.PAGE_SIZE)

    def update_rows(self, changes):
        changed = set()
        for path, row in changes:
            key = self.row_key(row) if row is not None else path
            pos = self._by_path.get(key)
            if pos is None or row is None:
                continue
            self.rows[pos] = row
            self._pending.pop(key, None)
            if self._in_flight is not None:
                self._in_flight.pop(key, None)
            self._waveform_cache.pop(key, None)
            changed.add(pos)
        start = end = None
        for pos in sorted(i for i in changed if i < self.visible):
            if end is None or pos != end + 1:
                if end is not None:
                    self.dataChanged.emit(self.index(start, 0), self.index(end, len(self.headers) - 1))
                start = pos
            end = pos
        if end is not None:
            self.dataChanged.emit(self.index(start, 0), self.index(end, len(self.headers) - 1))
        return len(changed)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else self.visible

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def canFetchMore(self, parent):
        return not parent.isValid() and self.visible < len(self.rows)

    def fetchMore(self, parent):
        if parent.isValid():
            return
        count = min(self.PAGE_SIZE, len(self.rows) - self.visible)
        if count <= 0:
            return
        self.beginInsertRows(QModelIndex(), self.visible, self.visible + count - 1)
        self.visible += count
        self.endInsertRows()

    def note(self, path):
        return self.notes.get(normalize_path(path), (0, "", "", False))

    def _value(self, row, column):
        if column in PERSONAL_COLUMNS:
            return self.note(row["path"])[PERSONAL_COLUMNS.index(column)]
        key = SORT_FIELDS.get(column)
        try:
            if column == COL_KEYWORDS and "keywords" not in row.keys():
                tags = json.loads(row["metadata_json"] or "{}")
                if isinstance(tags, dict):
                    return next((v for k,v in tags.items() if k.casefold() in ("keywords","txxx:keywords")), "")
                return ""
            return row[key] if key else None
        except (KeyError, IndexError, TypeError, ValueError):
            return None

    def display_text(self, row, column):
        value = self._value(row, column)
        if column in (COL_RATING, COL_COLOR, COL_COVER):
            return ""
        if column in (COL_MARK, COL_WAVEFORM, COL_BRIGHTNESS, COL_HARMONICITY, COL_NOISINESS):
            return ""
        if column == COL_DURATION:
            return format_duration(value or 0)
        if column == COL_CHANNELS:
            return format_channels(value or 0)
        if column == COL_RATE:
            return f"{value / 1000:g} kHz" if value else "—"
        if column == COL_LOUDNESS:
            return f"{value:.1f} dBFS" if value is not None and value > -900 else "—"
        return "" if value is None else str(value)

    def thumbnail(self, row, *, packed=False):
        path = normalize_path(row["path"])
        if path not in self._waveform_cache:
            if self.source_for_row(row) is not None and "waveform_data" not in row.keys():
                if self._in_flight is not None and path in self._in_flight:
                    return []
                self._pending[path] = row["path"]
                if self._in_flight is None and not self._batch_timer.isActive():
                    self._batch_timer.start()
                return []
            try:
                self._waveform_cache[path] = json.loads(row["waveform_data"] or "[]")
            except (KeyError, IndexError, TypeError, ValueError):
                self._waveform_cache[path] = []
        self._waveform_cache.move_to_end(path)
        peaks = self._waveform_cache[path]
        if isinstance(peaks, np.ndarray):
            return peaks if packed else peaks.tolist()
        return peaks if isinstance(peaks, (list, tuple, dict)) else []

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or index.row() >= self.visible:
            return None
        row = self.rows[index.row()]
        column = index.column()
        if role == Qt.DisplayRole:
            return self.display_text(row, column)
        if role == Qt.TextAlignmentRole:
            return RIGHT_ALIGNMENT if column in RIGHT_ALIGNED else None
        if column == COL_COVER and role in (Qt.AccessibleTextRole, Qt.ToolTipRole):
            library = self._value(row, COL_LIBRARY) or self.source_names.get(self.source_for_row(row))
            return tr("Library cover · {0}", library) if library else tr("Library cover")
        value = self._value(row, column)
        if column in PERSONAL_COLUMNS:
            if role == Qt.UserRole:
                return value
            if role in (Qt.AccessibleTextRole, Qt.ToolTipRole):
                if column == COL_RATING:
                    return tr("{0} of 5 · Click again to clear", value) if value else tr("Unrated · Click to rate")
                if column == COL_COLOR:
                    return tr(value) if value else tr("Choose a color")
                return (value + " · " if value else "") + tr("Click a tag to filter · Double-click to edit")
        if role in (Qt.AccessibleTextRole, Qt.AccessibleDescriptionRole):
            if role == Qt.AccessibleDescriptionRole:
                if column == COL_LOUDNESS:
                    return tr(RMS_DESCRIPTION)
                return row["path"] if column == COL_FILENAME else None
            if column == COL_FILENAME:
                name = str(value or row["path"])
                return tr("Playing, {0}", name) if row["path"] == self.playing_path else name
            if column == COL_MARK:
                return tr("Marked") if normalize_path(row["path"]) in self.marked_paths else tr("Unmarked")
            if column == COL_WAVEFORM:
                return tr("Waveform preview")
            if column in (COL_BRIGHTNESS, COL_HARMONICITY, COL_NOISINESS):
                return f"{value:.1f}%" if value is not None and value >= 0 else tr("Unavailable")
            return self.display_text(row, column)
        if role == Qt.ToolTipRole:
            if column == COL_FILENAME:
                if "candidate_note" in row.keys():
                    status = "  ·  ".join(sorted(row.get("candidate_status", ())))
                    return (row["candidate_note"] + status).rstrip() or None
                if self.source_names:
                    database = self.source_names.get(self.source_for_row(row))
                    if database:
                        score = ""
                        if "distance" in row.keys():
                            d = row["distance"]
                            score = tr(" · Distance {0:.3f}", d) if np.isfinite(d) else tr(" · Analysis unavailable")
                        return tr("Database · {0}{1}", database, score)
                return None
            if column == COL_LOUDNESS:
                return f"{self.display_text(row, column)}\n{tr(RMS_DESCRIPTION)}"
            return str(self.display_text(row, column) or "")
        if role == Qt.UserRole:
            if column == COL_FILENAME:
                return row["path"]
            if column == COL_WAVEFORM:
                return self.thumbnail(row)
            if column in (COL_BRIGHTNESS, COL_HARMONICITY, COL_NOISINESS):
                return max(0, value) if value is not None and value >= 0 else None
        if role == Qt.UserRole + 1 and column in (
            COL_DURATION,
            COL_RATE,
            COL_LOUDNESS,
            COL_BRIGHTNESS,
            COL_HARMONICITY,
            COL_NOISINESS,
        ):
            return value
        return None

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal:
            if section == COL_LOUDNESS and role in (Qt.ToolTipRole, Qt.AccessibleDescriptionRole):
                return tr(RMS_DESCRIPTION)
            if role == Qt.AccessibleTextRole and section == COL_MARK:
                return tr("Marked")
            if role == Qt.DisplayRole:
                return "" if section == COL_MARK else self.headers[section]
            if role == Qt.DecorationRole and section == COL_MARK:
                return icon("check_box")
        return super().headerData(section, orientation, role)

    def sort(self, column, order=Qt.AscendingOrder):
        reverse = order == Qt.DescendingOrder

        def key(row):
            value = self._value(row, column)
            return (value is None, str(value).casefold() if isinstance(value, str) else value or 0)

        if not self.rows or column in (COL_MARK, COL_WAVEFORM, COL_COVER):
            return
        # Qt creates persistent selection indexes in response to this signal.
        self.layoutAboutToBeChanged.emit()
        persistent = self.persistentIndexList()
        locations = [(self.row_key(self.rows[i.row()]), i.column()) for i in persistent]
        self.rows.sort(key=key, reverse=reverse)
        self._reindex()
        positions = [(self.position(path), col) for path, col in locations]
        # Keep the selection valid even when sorting moves it beyond the loaded page.
        self.visible = max(self.visible, max((row + 1 for row, _ in positions), default=0))
        self.changePersistentIndexList(persistent, [self.index(row, col) for row, col in positions])
        self.layoutChanged.emit()


class PathTable(QTableView):
    """Both views drag the same path-based selection, including multi-selection."""

    filesDropped = Signal(list)
    dragInitiated = Signal()
    dragCheckEnded = Signal()
    delivered = Signal(object, object)
    transferStatus = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setMouseTracking(True)
        self._origin = None
        self._mark_path = None
        self._drag_paths_snapshot = []
        self.drag_paths = ()
        self.creation_keys = []
        self.drag_check = None
        self._queued_drag = None

    def pending_drag_paths(self):
        if self._queued_drag:
            return self._queued_drag[0]
        if self.drag_check and not self.drag_check.cancelled:
            return self.drag_check.candidates
        return ()

    def cancel_file_drag(self):
        if self.drag_check and (self._queued_drag or not self.drag_check.cancelled):
            self.drag_check.cancel()
            self._queued_drag = None
            self.dragCheckEnded.emit()
            self.transferStatus.emit(tr("Transfer cancelled"))

    def _reset_file_drag(self):
        self._origin = None
        self._mark_path = None
        self._drag_paths_snapshot = []
        self.cancel_file_drag()

    def mousePressEvent(self, e):
        if e.button() == Qt.RightButton:
            model = self.model()
            model.context_press = True
            try:
                super().mousePressEvent(e)
            finally:
                model.context_press = False
            return
        if e.button() == Qt.LeftButton:
            self.model().select_all_pending = False
            self.cancel_file_drag()
            self._origin = e.position().toPoint()
            pressed = self.indexAt(e.position().toPoint())
            self._mark_path = None
            if pressed.isValid() and pressed.column() == COL_MARK:
                self._mark_path = pressed.siblingAtColumn(COL_FILENAME).data(Qt.UserRole)
                self._origin = None
                e.accept()
                return
            self._drag_paths_snapshot = (
                self.get_selected_paths()
                if self.selection_count() > 1 and pressed.isValid() and self.selectionModel().isSelected(pressed) else []
            )
            self.creation_keys = self.get_selected_keys() if 2 <= len(self._drag_paths_snapshot) <= 8 else []
        super().mousePressEvent(e)

    def mouseDoubleClickEvent(self, e):
        if e.button() != Qt.LeftButton:
            e.accept()
            return
        if e.button() == Qt.LeftButton and self.indexAt(e.position().toPoint()).column() == COL_MARK:
            e.accept()
            return
        super().mouseDoubleClickEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self._mark_path:
            path, self._mark_path = self._mark_path, None
            index = self.indexAt(e.position().toPoint())
            if index.column() == COL_MARK and index.siblingAtColumn(COL_FILENAME).data(Qt.UserRole) == path:
                self.clicked.emit(index)
            e.accept()
            return
        if e.button() == Qt.LeftButton:
            self.cancel_file_drag()
        self._origin = None
        self._drag_paths_snapshot = []
        super().mouseReleaseEvent(e)

    @staticmethod
    def _mime_for_paths(paths):
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(path) for path in paths])
        mime.setText("\r\n".join(paths))
        return mime

    def _selected_drag_paths(self):
        candidates = self._drag_paths_snapshot or self.get_selected_paths()
        paths = []
        seen = set()
        if not candidates:
            candidates = [self.currentIndex().siblingAtColumn(COL_FILENAME).data(Qt.UserRole)]
        for path in candidates:
            if not path:
                continue
            key = normalize_path(path)
            if key in seen:
                continue
            seen.add(key)
            paths.append(path)
        return paths

    def mouseMoveEvent(self, e):
        if self._mark_path and e.buttons() & Qt.LeftButton:
            return
        if (e.buttons() & Qt.LeftButton) and self._origin:
            if (e.position().toPoint() - self._origin).manhattanLength() >= QApplication.startDragDistance():
                paths = self._selected_drag_paths()
                if not self._drag_paths_snapshot:
                    self.creation_keys = self.get_selected_keys() if 1 <= self.selection_count() <= 8 else []
                self._origin = None
                self._drag_paths_snapshot = []
                self._check_file_drag(paths)
                return
        if self.drag_check and e.buttons() & Qt.LeftButton:
            return
        super().mouseMoveEvent(e)

    def _check_file_drag(self, paths, snapshot=None):
        if snapshot is None:
            window = self.window()
            wave = getattr(window, "wav", None)
            processing = getattr(wave, "processing", None)
            if processing and len(paths) == 1 and paths[0] != window.eq.path:
                # A drag can begin before the asynchronous preview switches files.
                processing = Processing(processing.bands) if window.eq.lock.isChecked() else Processing()
            snapshot = (processing, getattr(wave, "_transfer_dir", None))
        if not paths:
            self.transferStatus.emit(tr("Transfer failed · File unavailable"))
            return
        self.transferStatus.emit(tr("Checking files…"))
        if self.drag_check:
            # Bound retries to the newest gesture while an old OS call unwinds.
            self.drag_check.cancel()
            self._queued_drag = (paths, snapshot)
            return
        self.drag_check = FileDragCheck(paths, *snapshot)
        self.drag_check.finished.connect(self._files_ready)
        self.drag_check.start()

    def _files_ready(self):
        check, self.drag_check = self.drag_check, None
        queued, self._queued_drag = self._queued_drag, None
        if not queued:
            self.dragCheckEnded.emit()
        if check.cancelled or queued or not self.isEnabled() or not QApplication.mouseButtons() & Qt.LeftButton:
            check.discard()
        if not self.isEnabled() or not QApplication.mouseButtons() & Qt.LeftButton:
            if queued or not check.cancelled:
                self.transferStatus.emit(tr("Transfer cancelled"))
            return
        if queued:
            self._check_file_drag(*queued)
            return
        if check.cancelled:
            return
        if check.error:
            self.transferStatus.emit(tr("Transfer failed · ") + check.error)
            return
        if not check.paths:
            self.transferStatus.emit(tr("Transfer failed · File unavailable"))
            return
        self.dragInitiated.emit()
        # The DAW payload may contain rendered copies. Internal targets need the indexed originals.
        self.drag_paths = tuple(check.candidates)
        self.internal_drop = False
        drag = QDrag(self)
        drag.setMimeData(self._mime_for_paths(check.paths))
        self.transferStatus.emit(tr("Files ready · Drop into your DAW"))
        result = Qt.IgnoreAction
        try:
            result = drag.exec(Qt.CopyAction)
            if self.internal_drop:
                self.transferStatus.emit("")
                return
            if result == Qt.CopyAction:
                self.delivered.emit(getattr(check, "original_paths", check.paths), check.paths)
            self.transferStatus.emit(
                tr("Transfer cancelled") if result == Qt.IgnoreAction else tr("Transferred {0:,} file(s)", len(check.paths))
            )
        except RuntimeError as error:
            self.transferStatus.emit(tr("Transfer failed · {0}", error))

        finally:
            self.drag_paths = ()
            self.creation_keys = []
            if self.internal_drop or result != Qt.CopyAction:
                check.discard()

    def _is_own_drag(self, e):
        src = e.source()
        return src is not None and src.window() == self.window()

    def dragEnterEvent(self, e):
        if self._is_own_drag(e):
            e.ignore()
            return
        e.acceptProposedAction() if e.mimeData().hasUrls() else e.ignore()

    def dragMoveEvent(self, e):
        if self._is_own_drag(e):
            e.ignore()
            return
        e.acceptProposedAction() if e.mimeData().hasUrls() else e.ignore()

    def dropEvent(self, e):
        if self._is_own_drag(e):
            e.ignore()
            return
        if e.mimeData().hasUrls():
            paths = [u.toLocalFile() for u in e.mimeData().urls() if u.toLocalFile()]
            if paths:
                self.filesDropped.emit(paths)
                e.acceptProposedAction()
        else:
            e.ignore()

    def selectAll(self):
        model = self.model()
        if model.partial:
            self.clearSelection()
            model.select_all_pending = True
            model.selectAllDeferred.emit()
            return
        model.expose(len(model.rows))
        super().selectAll()

    def selection_count(self):
        # Rows are selected as full ranges. Avoid expanding a select-all into model indexes.
        return sum(r.height() for r in self.selectionModel().selection() if r.left() == 0)

    def _selected_rows(self):
        rows = self.model().rows
        ranges = sorted((span.top(), span.bottom()) for span in self.selectionModel().selection() if span.left() == 0)
        for start, end in ranges:
            for position in range(start, end + 1):
                yield rows[position]

    def get_selected_paths(self):
        rows = self.model().rows
        if isinstance(rows, CompactRows) and self.selection_count() == len(rows):
            return rows.paths()
        return [row["path"] for row in self._selected_rows()]

    def get_selected_keys(self):
        model = self.model()
        if isinstance(model.rows, CompactRows) and self.selection_count() == len(model.rows) == len(model._by_path):
            return sorted(model._by_path, key=model._by_path.__getitem__)
        return [model.row_key(row) for row in self._selected_rows()]


class FileTable(PathTable):
    personalClick = Signal(object, object, bool)
    arrowNav = Signal()
    itemSelectionChanged = Signal()
    cellClicked = Signal(int, int)
    waveformClicked = Signal(str, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._file_model = FileTableModel([], self)
        self.setModel(self._file_model)
        self.verticalScrollBar().valueChanged.connect(self._trim_thumbnail_requests)
        self._arrow_pending = False
        self._context_row = None
        self.selectionModel().selectionChanged.connect(self._selection_changed)
        self.model().modelReset.connect(self._clear_context_row)
        self.selectionModel().currentRowChanged.connect(self._refresh_current_rows)
        self.clicked.connect(lambda index: self.cellClicked.emit(index.row(), index.column()))
        self.frozen = None
        self.pin_name = True
        self.compact = False
        self.auto_library = True
        self.auto_description_width = DEFAULT_COL_WIDTHS[COL_DESCRIPTION]
        self.playing_path = ""
        self.match_pattern = None
        self.highlight_text = self.highlight_background = True
        self.played_paths = set()
        self.progress = 0.0
        self.hovered_row = -1
        self._layout_timer = QTimer(self)
        self._layout_timer.setSingleShot(True)
        self._layout_timer.timeout.connect(self._fit_columns)

    def _clear_context_row(self):
        self._context_row = None

    def _selection_changed(self):
        self.model().select_all_pending = False
        self._context_row = self.currentRow() if self.model().context_press else None
        self.itemSelectionChanged.emit()

    def _activate_context_row(self, index):
        if self._context_row == index.row() and index.column() != COL_MARK:
            self._clear_context_row()
            if index.column() != COL_WAVEFORM and self.selection_count() == 1:
                self.itemSelectionChanged.emit()

    def mousePressEvent(self, event):
        index = self.indexAt(event.position().toPoint())
        if event.button() == Qt.LeftButton and index.column() in PERSONAL_COLUMNS and not event.modifiers():
            self._reset_file_drag()
            self._note_press = (index, index.siblingAtColumn(COL_FILENAME).data(Qt.UserRole))
            event.accept()
            return
        self._note_press = None
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        index = self.indexAt(event.position().toPoint())
        if event.button() == Qt.LeftButton and index.column() in PERSONAL_COLUMNS:
            self._note_press = None
            if index.column() == COL_PERSONAL:
                self.personalClick.emit(index, event.position().toPoint(), True)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event):
        point = event.position().toPoint()
        if event.button() == Qt.LeftButton and getattr(self, "_note_press", None):
            index, path = self._note_press
            self._note_press = None
            if self.indexAt(point) == index and path == index.siblingAtColumn(COL_FILENAME).data(Qt.UserRole):
                self.personalClick.emit(index, point, False)
            event.accept()
            return
        index = self.indexAt(point)
        click = event.button() == Qt.LeftButton and self._origin is not None and index.column() == COL_WAVEFORM
        super().mouseReleaseEvent(event)
        if click and index.isValid() and not event.modifiers():
            rect = self.visualRect(index)
            ratio = (point.x() - rect.left() - 2) / max(1, rect.width() - 4)
            self.waveformClicked.emit(self._file_model.rows[index.row()]["path"], min(1., max(0., ratio)))

    def _trim_thumbnail_requests(self):
        if self.isHidden():
            return
        first = self.rowAt(0)
        last = self.rowAt(self.viewport().height() - 1)
        model = self._file_model
        if first < 0 or self.isColumnHidden(COL_WAVEFORM):
            return
        last = last if last >= 0 else model.visible - 1
        page = min(64, max(1, last - first + 1))
        start, end = max(0, first - page), min(model.visible, last + page + 1)
        model.retain_pending(start, end - 1)
        for pos in range(start, end):
            model.thumbnail(model.rows[pos], packed=True)

    def setup_columns(self):
        from .delegates import ResultDelegate

        frozen = self.frozen = PathTable(self)
        frozen.hide()
        frozen.setObjectName("frozenName")
        frozen.setFocusPolicy(Qt.NoFocus)
        frozen.setFocusProxy(self)
        frozen.setModel(self.model())
        frozen.setSelectionModel(self.selectionModel())
        frozen.verticalHeader().hide()
        frozen.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        frozen.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        frozen.setShowGrid(False)
        frozen.setAlternatingRowColors(True)
        for col in range(self.columnCount()):
            frozen.setColumnHidden(col, col != COL_FILENAME)
        for view in (self, frozen):
            view.clicked.connect(self._activate_context_row)
            self.model().modelAboutToBeReset.connect(view._reset_file_drag)
            self.selectionModel().selectionChanged.connect(view.cancel_file_drag)
            view.setItemDelegate(ResultDelegate(self, view))
            view.entered.connect(lambda index: self._hover(index.row()))
            view.viewportEntered.connect(lambda: self._hover(-1))
            view.viewport().installEventFilter(self)
        self.model().modelReset.connect(lambda: self._hover(-1))
        frozen.doubleClicked.connect(self.doubleClicked)
        frozen.dragInitiated.connect(self.dragInitiated)
        frozen.delivered.connect(self.delivered)
        frozen.transferStatus.connect(self.transferStatus)
        frozen.filesDropped.connect(self.filesDropped)
        frozen.setContextMenuPolicy(Qt.CustomContextMenu)
        frozen.customContextMenuRequested.connect(self.customContextMenuRequested)
        self.verticalScrollBar().valueChanged.connect(frozen.verticalScrollBar().setValue)
        frozen.verticalScrollBar().valueChanged.connect(self.verticalScrollBar().setValue)
        header = self.horizontalHeader()
        other = frozen.horizontalHeader()
        other.setSectionsClickable(True)
        other.setSectionResizeMode(QHeaderView.Fixed)
        other.sortIndicatorChanged.connect(
            lambda column, order: self.horizontalHeader().setSortIndicator(column, order)
        )
        header.sectionResized.connect(self._schedule_fit)
        header.sectionMoved.connect(self._schedule_fit)
        header.geometriesChanged.connect(self._schedule_fit)
        header.sortIndicatorChanged.connect(self._schedule_fit)
        self.horizontalScrollBar().valueChanged.connect(self.sync_frozen)
        self.update_density()
        self._schedule_fit()

    def _refresh_current_rows(self, current, previous):
        from . import theme

        # Changing the lead row in a multi-selection need not change the selection.
        if theme.signal:
            for view in (self, self.frozen):
                if view is not None:
                    for index in (previous, current):
                        if index.isValid():
                            row = index.row()
                            view.viewport().update(0, view.rowViewportPosition(row), view.viewport().width(), view.rowHeight(row))

    def _hover(self, row):
        if self.hovered_row != row:
            old, self.hovered_row = self.hovered_row, row
            for view in (self, self.frozen):
                for pos in (old, row):
                    if pos >= 0:
                        view.viewport().update(
                            0, view.rowViewportPosition(pos), view.viewport().width(), view.rowHeight(pos)
                        )

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Leave and self.frozen and obj in (self.viewport(), self.frozen.viewport()):
            self._hover(-1)
        return super().eventFilter(obj, event)

    def set_playing_path(self, path):
        previous = self.playing_path
        if previous:
            self.played_paths.add(previous)
        self.progress = 0.0
        self.playing_path = self._file_model.playing_path = path
        for item in (previous, path):
            if item and (row := self._file_model.position(item)) is not None and row < self.rowCount():
                self._file_model.dataChanged.emit(self.model().index(row, 0), self.model().index(row, self.model().columnCount()-1))

    def set_highlight(self, text, filters):
        groups, _, filters, _ = resolved_terms(text, filters)
        patterns = []
        for group in groups:
            expanded = ((word, phrase) for term, phrase in group for word in ((term,) if phrase else alternatives(term, filters)))
            for term, phrase in expanded:
                words = re.findall(r"[^\W_]+", term)
                if not words:
                    continue
                pattern = r"[\W_]+".join(map(re.escape, words))
                if filters.match != "fuzzy":
                    pattern = r"(?<![^\W_])" + pattern
                if filters.match == "exact" or phrase:
                    pattern += r"(?![^\W_])"
                patterns.append(pattern)
        patterns.extend(re.escape(tag.strip()) for tag in re.split("[,;，；]", filters.keywords) if tag.strip())
        self.match_pattern = re.compile("|".join(sorted(set(patterns), key=len, reverse=True)), re.I) if patterns else None

    def set_progress(self, ratio):
        if self.playing_path:
            self.progress = ratio
            row = self._file_model.position(self.playing_path)
            if row is not None and row < self.rowCount():
                self.update(self.model().index(row, COL_WAVEFORM))

    def update_density(self):
        from . import theme

        height = max(theme.ROW, self.fontMetrics().height() + 12)
        if self.compact:
            height -= 4
        # Keep results usable when filters, task progress and a notice share a short window.
        chrome = (
            self.horizontalHeader().sizeHint().height()
            + self.horizontalScrollBar().sizeHint().height()
            + 2 * self.frameWidth()
        )
        self.setMinimumHeight(chrome + 2 * height)
        for view in (self, self.frozen):
            if view:
                view.verticalHeader().setMinimumSectionSize(height)
                view.verticalHeader().setDefaultSectionSize(height)

    def _schedule_fit(self, *args):
        self._layout_timer.start(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.frozen:
            self._schedule_fit()

    def _fit_columns(self):
        header = self.horizontalHeader()
        if self.auto_library:
            width = self.viewport().width()
            description = self.columnWidth(COL_DESCRIPTION)
            if description and description != self.auto_description_width:
                self.auto_description_width = None
            other_width = header.length() - self.columnWidth(COL_LIBRARY)
            # Let tag columns scroll while the main file fields fit.
            for col in (COL_KEYWORDS, COL_PERSONAL):
                other_width -= self.columnWidth(col)
            if description and self.auto_description_width:
                # Absorb a partial trailing column in Description. A manual resize takes precedence.
                other_width += DEFAULT_COL_WIDTHS[COL_DESCRIPTION] - description
            hide = other_width + DEFAULT_COL_WIDTHS[COL_LIBRARY] > width
            if hide != self.isColumnHidden(COL_LIBRARY):
                self.setColumnHidden(COL_LIBRARY, hide)
            if description and self.auto_description_width:
                default = DEFAULT_COL_WIDTHS[COL_DESCRIPTION]
                choices = []
                edge = 0
                for i in range(header.count()):
                    col = header.logicalIndex(i)
                    edge += self.columnWidth(col)
                    if i >= header.visualIndex(COL_DESCRIPTION) and not self.isColumnHidden(col):
                        choices.append(width - edge + description)
                desired = min(choices, key=lambda size: abs(size - default), default=default)
                self.auto_description_width = desired if 132 <= desired <= 300 else default
                if description != self.auto_description_width:
                    self.setColumnWidth(COL_DESCRIPTION, self.auto_description_width)
        self.sync_frozen()

    def sync_frozen(self):
        frozen = self.frozen
        if not frozen:
            return
        if not self.pin_name or self.isColumnHidden(COL_FILENAME) or self.columnViewportPosition(COL_FILENAME) >= 0:
            frozen.hide()
            return
        viewport = self.viewport()
        header = self.horizontalHeader()
        width = min(self.columnWidth(COL_FILENAME), viewport.width() // 2)
        frozen.setColumnWidth(COL_FILENAME, width)
        other = frozen.horizontalHeader()
        with QSignalBlocker(other):
            other.setFixedHeight(header.height())
            other.setSortIndicator(header.sortIndicatorSection(), header.sortIndicatorOrder())
            other.setSortIndicatorShown(header.isSortIndicatorShown())
        frozen.setGeometry(viewport.x(), viewport.y() - header.height(), width, viewport.height() + header.height())
        if frozen.isHidden():
            frozen.show()
            frozen.raise_()
        frozen.verticalScrollBar().setValue(self.verticalScrollBar().value())

    def scrollTo(self, index, hint=QAbstractItemView.EnsureVisible):
        # A current-index change in the pinned view must not reset horizontal scrolling.
        if self.frozen and not self.frozen.isHidden() and index.column() == COL_FILENAME:
            col = self.columnAt(self.frozen.width() + 1)
            if col >= 0 and col != COL_FILENAME:
                index = index.siblingAtColumn(col)
        super().scrollTo(index, hint)

    def setColumnCount(self, count):
        if count != len(self._file_model.headers):
            self._file_model.headers = [""] * count

    def setHorizontalHeaderLabels(self, headers):
        self._file_model.headers = list(headers)
        self._file_model.headerDataChanged.emit(Qt.Horizontal, 0, len(headers) - 1)

    def setHorizontalHeaderItem(self, column, item):
        self._file_model.headerDataChanged.emit(Qt.Horizontal, column, column)

    def setRowCount(self, count):
        if count == 0:
            self._file_model.set_rows([])

    def setItem(self, row, column, item):
        return

    def remove_result(self, row):
        model = self._file_model
        if not 0 <= row < model.visible:
            return
        with QSignalBlocker(self):
            model.beginRemoveRows(QModelIndex(), row, row)
            removed = model.rows.pop(row)
            key = model.row_key(removed)
            path_key = normalize_path(removed["path"])
            model.visible -= 1
            model._sources.pop(key, None)
            model._pending.pop(path_key, None)
            if model._in_flight is not None:
                model._in_flight.pop(path_key, None)
            model._waveform_cache.pop(path_key, None)
            model._reindex()
            model.endRemoveRows()

    def snapshot(self):
        current = None
        current_key = None
        current_index = self.currentIndex()
        if current_index.isValid() and current_index.row() < len(self._file_model.rows):
            row = self._file_model.rows[current_index.row()]
            current = row["path"]
            current_key = self._file_model.row_key(row)
        selected = tuple(self.get_selected_paths())
        keys = tuple(self.get_selected_keys())
        return TableSelection(selected, current, self.verticalScrollBar().value(), keys, current_key)

    def set_rows(self, rows, selection=None, *, positions=None, sources=None, keep_thumbnails=False):
        state = self.snapshot() if selection is None else selection
        with QSignalBlocker(self):
            self._file_model.set_rows(rows, positions=positions, sources=sources, keep_thumbnails=keep_thumbnails)
            self.restore_selection(state)
            self.doItemsLayout()
            if state.reveal and self.currentIndex().isValid():
                self.scrollTo(self.currentIndex(), QAbstractItemView.PositionAtCenter)
            else:
                self.verticalScrollBar().setValue(state.scroll)
        if rows and self.isVisible():
            self._trim_thumbnail_requests()

    def restore_selection(self, state):
        model = self._file_model
        with QSignalBlocker(self):
            if state.keys and len(state.keys) > model.PAGE_SIZE and not model._shared_paths:
                matches = sorted({model._by_path[key] for key in state.keys if key in model._by_path})
            else:
                selected_keys = state.keys or state.paths
                matches = sorted({pos for key in selected_keys if (pos := model.position(key)) is not None})
            current = model.position(state.current_key) if state.current_key else None
            if current is None:
                current = model.position(state.current)
            model.expose(
                max(matches + [(current if current is not None else -1), state.scroll + model.PAGE_SIZE - 1]) + 1
            )
            sm = self.selectionModel()
            selection = QItemSelection()
            start = 0
            for offset, row in enumerate(matches):
                if offset + 1 == len(matches) or matches[offset + 1] != row + 1:
                    selection.select(model.index(matches[start], 0), model.index(row, model.columnCount() - 1))
                    start = offset + 1
            sm.select(selection, QItemSelectionModel.ClearAndSelect)
            if current is not None or matches:
                sm.setCurrentIndex(
                    model.index(current if current is not None else matches[0], COL_FILENAME),
                    QItemSelectionModel.NoUpdate,
                )

    def update_path(self, path, row):
        return self._file_model.update_path(path, row)

    def item(self, row, column):
        index = self._file_model.index(row, column)
        if not index.isValid():
            return None
        item = QTableWidgetItem(str(index.data(Qt.DisplayRole) or ""))
        item.setData(Qt.UserRole, index.data(Qt.UserRole))
        item.setData(Qt.UserRole + 1, index.data(Qt.UserRole + 1))
        return item

    def currentRow(self):
        return self.currentIndex().row()

    def setCurrentCell(self, row, column):
        self.setCurrentIndex(self._file_model.index(row, column))
        self.selectRow(row)

    def rowCount(self):
        return self._file_model.rowCount()

    def columnCount(self):
        return self._file_model.columnCount()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.model().select_all_pending = False
            for view in (self, self.frozen):
                if view and view.pending_drag_paths():
                    view.cancel_file_drag()
                    e.accept()
                    return
        if e.key() in (Qt.Key_Up, Qt.Key_Down):
            self._arrow_pending = True
        super().keyPressEvent(e)
        if e.key() in (Qt.Key_Up, Qt.Key_Down):
            self._arrow_pending = False
            self.arrowNav.emit()
